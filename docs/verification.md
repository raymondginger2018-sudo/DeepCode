# Verification Baseline

<!--
append-only：往文件**末尾**追加一个新条目，不要改写上面的历史条目。
复制 `.deepcode/skills/verification-baseline/templates/verification.md` 的条目块，改成本次
实际跑的 revision / 环境 / 结果。
不要放 deepseek-harness/docs/（上游树）——那里每加一个 .md 都会触发 doc-budget / i18n /
verify-md-links 一串门禁并与每次上游合并冲突，正好是这份记录要解决的问题本身。
-->

## 2026-09-18 — MiniMax Code CLI 方法论移植（2 skill + 1 纪律 + 1 工具）与门禁定性

**Revision**

| 项 | 值 |
| --- | --- |
| 本仓 | 本工具层仓库（fork 自有 `scripts/` `tests/` `docs/`）working tree |
| 本仓工作树 | `dirty`（未提交；本次新增 6 个文件 + 2 个基线文件 + 4 个 skill，见下"本次 scope"） |
| 交叉仓 | 同级 `deepseek-harness/`（被 fork 的上游树）HEAD = `ad45b13c48` |
| 交叉仓基线 tag | `dsh-v0.1.6-alpha.2` = `ddefc45fbc`（已是 HEAD 祖先） |
| 交叉仓 divergence | 246 文件（已 `--write` 落盘到 `.dsh-upgrade-baseline.json`） |
| 是否已 graft 祖先 | 是（`dsh-v0.1.6-alpha.2` 已是 HEAD 祖先） |

**本次 scope（读 FAIL 条目时必须一起看）**

新增，全部为本仓自有工具层，不触碰 `core/` 运行时路径：

- `scripts/dsh_upgrade_baseline.py`（372 行）+ `tests/test_dsh_upgrade_baseline.py`（337 行，22 用例）
- `scripts/skill_scan.py`（670 行）+ `tests/test_skill_scan.py`（324 行，76 用例）
- `.skill-scan-baseline`（253 条既有 finding 基线）
- `.dsh-upgrade-baseline.json`（246 条 divergence 基线）
- `docs/verification.md`（本文件，95 行）
- `.deepcode/skills/{verify-all-runtime-sinks,cross-layer-drift-sweep,verification-baseline,webwright}/`
- 2 处修复：`tests/test_skill_scan.py` 5 个夹具行加 `# deepcode-scan-ignore`；
  `dsh_upgrade_baseline.py` 的 `DEFAULT_REPO` 由绝对路径改为按 `__file__` 推同级 `deepseek-harness/`

**Environment**

| 项 | 值 |
| --- | --- |
| OS / arch | Windows 10.0.26200 / x64 |
| shell | Git Bash（MSYS / MINGW64_NT-10.0-26200） |
| Python | 3.14.7 |
| pytest / ruff | 9.1.1 / 0.16.6 |
| Node | v25.2.1 |
| 关键开关 | `DSH_PERMISSION_MODE` 未设；`DEEPCODE_SYNC_LEDGER` 未设（gate 6 因此 SKIP） |

**Gates**

| Gate / 命令 | 结果 | 规模 | 备注 |
| --- | --- | --- | --- |
| `ruff check`（6 个新文件） | PASS | 6 files | 先红后绿：`PLW1510`（`subprocess.run` 缺 `check=`）已加 `check=False` 修掉 |
| `scan_secrets.py tests/test_skill_scan.py` | PASS | 1 file | 先红后绿：5 条夹具行触 `openai-key`/`anthropic-key`/`github-pat`/`slack-token`/`generic-assignment`。**这是本次引入的真红**，按仓规加行内 `# deepcode-scan-ignore` 修掉，未改弱 scanner、未加 allowlist |
| `pytest`（3 个新测试文件） | PASS | 167 passed / 1 skipped | skip = symlink 用例需管理员权限 |
| `skill_scan.py --root .deepcode/skills` | PASS | 133 skills / 1032 files，0 new ≥ high | 593 条 finding 全落在 baseline 内；`harmony-next` 触 500 文件/skill 上限（已显式打 note，非静默） |
| `dsh_upgrade_baseline.py --check` | PASS | 246 recorded == 246 now | — |
| `dsh_upgrade_baseline.py --plan dsh-v0.1.6-alpha.2` | PASS | — | 正确 short-circuit：tag 已是祖先 |
| 交叉核对：脚本 vs 手跑 git | PASS | 246 == 246 | `git -C deepseek-harness diff --name-only dsh-v0.1.6-alpha.2 HEAD \| wc -l` |
| `scan_secrets.py <9 个新文件>` | PASS | rc=0 | — |
| `check_local_paths.py <9 个新文件>` | PASS | rc=0 | 先红后绿：`dsh_upgrade_baseline.py` 原先内嵌绝对路径、本文件引言也曾写进字面路径，均已改掉 |
| `land_check.py --quick` gate 1 secret-scan | PASS | — | — |
| `land_check.py --quick` gate 2 file-size | **FAIL** | 1 new file | **既有债务，见下** |
| `land_check.py --quick` gate 3 skill-audit | PASS | — | — |
| `land_check.py --quick` gate 5 pytest (smoke) | PASS | — | — |
| `land_check.py --quick` gate 6 ledger landings | SKIP→PASS | — | `DEEPCODE_SYNC_LEDGER` 未设；fresh clone 上本就无 ledger，SKIP 不是绿 |

**FAIL 条目 scope 限定（gate 2 / file-size）**

唯一新增超限文件是 `deepcode_security/mcp_servers/router_mcp_server.py`（2301 行）。**与本次改动无关**，定性依据是检查器的输入集合而非"看起来像既有"：

1. 该文件 `git diff HEAD` 为空 —— 本工作树未改它；
2. `git show HEAD:deepcode_security/mcp_servers/router_mcp_server.py | wc -l` = **2301** —— 超限在 HEAD 里就已存在，与工作树无关（这是最强的一条证据，不依赖"看起来像既有"）；
3. `.size-allowlist` 中无该条目（`grep -c` = 0）—— 它是在某次无关提交（`070109a7` / `eff3e57a`）里被提交超限的；
4. 本次 6 个文件最长 767 行，全部远低于 1200 阈值。

影响范围：只影响 `land_check` 的 file-size 门；**不影响**本次移植的任何行为，也不影响 DSH 侧。

**由此派生的硬后果：本仓当前任何 commit 都会被 pre-commit 拦下。** `check-file-sizes` 这个 hook
是 `pass_filenames: false`（repo 全域扫，不看 staged），而它 rc=1；`.git/hooks/pre-commit` 确实
装着 pre-commit。**这不是本次引入的**，但意味着本轮改动**无法提交**；不用 `--no-verify`
绕过（仓规明令禁止）。

**处置（已获用户批准，属于对仓规的一次显式例外）**：把该文件作为**既有债务**补进
`.size-allowlist`，行内注明「HEAD 既有债务，非本轮引入」。理由与边界：

- 仓规「不往 allowlist 加新文件」要防的是**用白名单给自己的新文件开后门**；这里加的是
  HEAD 上就已超限的文件，且已在证据 2 里证明不依赖本轮工作树——性质是**记录债务**而非免除义务；
- 例外**仅此一条**，且行内写了后续动作（"先记录后拆"）；该文件一旦拆到 1200 以下，
  这一行按 allowlist 头部约定删除；
- 顺带发现（**未处理，属既有漂移**）：allowlist 里的行数注释已普遍过期（例如
  `turn_service.py` 记 2068、实际 2194）。检查器只看"路径是否在名单里"，不看那个数字，
  所以不影响门禁结果；但 `--write-allowlist` 可一次性校正，需要时单独做。

**本轮证伪掉的两个疑似缺陷（记录以免后来人重查）**

- **`skill_scan.py --json | json.load(sys.stdin)` 解析失败** —— 不是工具缺陷。生产端（`scripts/skill_scan.py:550-553`）已 `reconfigure(encoding="utf-8")`；失败的是我这边的消费者用 locale(cp936) 解码 stdin。改用 `sys.stdin.buffer.read().decode("utf-8")` 后，220011 字节 JSON 正常解析。**这是接线错误，未改代码。**
- **`dsh_upgrade_baseline.py` 输出里的 em-dash 在 cp936 控制台下疑似崩** —— 不成立。`U+2014` 在 cp936 中可编码，只会显示成 `??`，不会抛 `UnicodeEncodeError`；捕获输出里的乱码来自"cp936 字节按 UTF-8 解码"，是采集侧的错觉。**未改代码。**

**本轮真实修复（2 处，都不是脚手架）**

1. `--check`/`--write` 会**静默忽略** `--from`（`check_baseline()` 根本不收这个参数）。后果方向很坏：`--check --from <旧 tag>` 会对"整段 divergence 变了吗"给出绿，而操作者问的是"自 <旧 tag> 起我漂了没"——一个验证工具回答了没人问的问题，比拒绝回答更危险。已在 `main()` 加显式拒绝（`--from` 仅 `--plan` 可用，exit 2），并补 3 条回归用例。
2. `DEFAULT_REPO` 原写作一个绝对路径字面量（本机工作区根 + `deepseek-harness`）。改为由
   `__file__` 推同级 `deepseek-harness/`。原因有二：硬编码路径在任何别的 clone 上都是错的；
   而且它正是 `scripts/check_local_paths.py` 要清掉的"本机痕迹"（该检查器覆盖工作区根的
   反斜杠形式与 MSYS `/c/...` 形式，我原先写的前斜杠形式恰好绕过了它——**绕过一个"清自己
   痕迹"的门禁不算通过它**）。改后 `--check` 仍返回 246 == 246，22 个用例全绿。

**NOT RUN / Gaps**

- `NOT RUN`：**真机端到端活体验收**——未验证重启 DSH web 后 catalog 是否真出现这 3 个新 skill。原因：skill 生效需重启 DSH（约 110–115 s），且本次改动不含任何运行时路径；session 启动时抓的 skill catalog 是快照，不能当"加载失败"的证据。
- `NOT RUN`：full `pytest`（只跑了 3 个目标文件 + `land_check` 的 smoke）。
- ✅ **已补验（同轮稍后）**：`land_check --quick` 重跑 **6/6 全 PASS**——`check-file-sizes` rc 由 1 转 0（见上"处置"），此后 `pre-commit` 实跑一次并通过，本轮产物已入库。
- 部分补验：`check-local-paths.py --staged` 与 `scan_secrets.py --staged` 的 **staged 形态**在提交那一刻由 pre-commit 实际执行并通过（`check-local-paths` 是 `--staged`，`scan-secrets` 是 `--staged`）。此前另用等价更弱的证据：两者都收位置参数，对 9 个新文件直接跑过，均 rc=0。
- 部分补验（**比原判断乐观，但仅为观察、机制未查**）：新 skill 是否被 DSH 看到。原先记为"未重启不可知"；实际在**未重启**的同一 session 里，skill catalog 后续刷新中出现了 `verification-baseline`（**1/4**）。另 3 个（`verify-all-runtime-sinks` / `cross-layer-drift-sweep` / `webwright`）仍未见。**未查加载器为何只收其一**，故不声称"移植成功"——只记录"至少 1 个已被活体加载"，其余待重启后复核。
- `NOT RUN`：`.deepcode/skills/` 被 `.gitignore` 排除（`/.deepcode/`），因此 4 个 skill **不在 git 里**——只有磁盘上有。这是本仓既有约定（项目级 skill 根目录），本次不改 `.gitignore`；但也意味着新克隆上这 4 个 skill 等于不存在，与"门禁在磁盘上却不在仓库里"是同一类陷阱。**若要长期留存，需另做决定。**
- `NOT RUN`：`webwright` skill 的真实网页任务验收。
- 离线/夹具结论**不**构成活体验收。

**结论**

本次移植的 4 个产物在 revision + 环境如上时全部可用；`land_check --quick` 6 个门最终 **6/6 PASS**。过程中出现的唯一红灯是既有债务（`router_mcp_server.py` 在 HEAD 上就 2301 行），按"先定性、再处置"的纪律先证明它与本轮无关，再以一条显式例外的 allowlist 记录它——没有用 `--no-verify`，也没有把门禁调弱。

本文件的 PASS **不等于**任何 commit 的 PASS：它描述的是"提交前落盘的那份文件 + 上表环境"。提交后的复核与 commit sha 见下条追加记录。

---

## 2026-09-18（追加）— 入库结果与两条环境级发现

**Revision**

| 项 | 值 |
| --- | --- |
| 本仓分支 | `fix/acl-spawn-stall-and-test-hygiene` |
| 入库 commit | `2e0ba158`（6 文件：`tool_guard` + `skill_scan` + scan 基线 + allowlist 那一行）<br>`62f0457b`（4 文件：upgrade 工具 + divergence 基线 + 本文件正文）<br>本追加记录随**其自身那次 commit** 入库（见 `git log -- docs/verification.md` 最新一条） |
| 提交方式 | 普通 `git commit`；pre-commit **10 个 hook 全绿**（3 个因无匹配文件 Skipped）；**未用** `--no-verify` |
| 交叉仓 | 未变，仍 HEAD = `ad45b13c48` |

**发现 1（阻塞级，属环境不属代码）：本仓此前任何 commit 都可能卡在 Go 代理上**

`.pre-commit-config.yaml` 的 `actionlint` 是 **golang 语言** hook，首次使用要 `go install ./...` 拉依赖。
而本机 **`proxy.golang.org` 在 IPv4 与 IPv6 上都超时**（对照：`github.com` / `pypi.org` /
`registry.npmjs.org` / `goproxy.cn` 均 200）。后果与提交内容无关：**每次 commit 都先卡在
"Installing environment for actionlint" 然后失败**——这会让"门禁报红"看起来像自己改坏了。

处置：提交时给 `GOPROXY=https://goproxy.cn,direct GOSUMDB=off`。**这是把门禁救活，不是绕过它**：
该 hook 在两次 commit 里都真的执行了，结论是 `(no files to check)`（它只认 workflow 文件）。
**不建议**改用它法 `SKIP=actionlint` 做常规手段——那才是跳过门禁。

**发现 2：首次提交时 `ruff-format` 会就地重写新文件**

`ruff`/`ruff-format`（`args: [--fix]`）对未格式化文件会改盘，于是第一次 `git commit` 以
"files were modified by this hook" 结束——**这是 hook 在正常工作，不是失败**。重排后重跑：
167 passed / 1 skipped；`ruff check` + `ruff format --check` 全绿；`--check` 仍 246 == 246。

**观察（非结论）：新 skill 的活体可见性**

在**未重启** DSH 的同一 session 里，skill catalog 刷新后出现了 `verification-baseline`（4 个中的 1 个），
另 3 个未见。**未查加载器机制**，故不据此声称"移植成功"。

**仍未做**

- `NOT RUN`：full `pytest`（累积只跑了 4 个目标文件，未跑全库）。
- `NOT RUN`：`webwright` 的真实网页任务验收。
- `NOT RUN`：`.deepcode/skills/` 仍被 `.gitignore` 排除 ⇒ 4 个新 skill **不入库**，新克隆上不存在。
- 待办：`deepcode_security/mcp_servers/router_mcp_server.py` 拆到 1200 行以下后，从 `.size-allowlist` 删掉那一行。

---

## 2026-09-19 — LoopX 适配 P0/P1 落地（决策信封 + spend-after-writeback）与全量 pytest 首次定性

**Revision**

| 项 | 值 |
| --- | --- |
| 本仓 working tree | `6dc9ddcb`（branch `fix/acl-spawn-stall-and-test-hygiene`） |
| 是否 dirty | 是：`dirty=318`（其中 `untracked=282`）。**其中本次相关只有 7 个**（4 modified + 3 untracked），其余均为既有脏文件，与本结论无关 |
| 本次 scope | 新增 `core/schedule/should_run.py`(184) / `core/schedule/turn_transaction.py`(159)；改 `core/schedule/scheduler.py` / `core/schedule/__init__.py` / `cli/schedule_cli.py` / `tests/test_schedule.py`（合计 `+542 -14`）；新增调研报告 `docs/2026-09-19_调研-LOOPX与DEEPCODE适配评估-report.md` |
| 触碰的运行时路径 | 有：`core/schedule/`（自唤醒调度）与 `cli/schedule_cli.py`。**默认路径不变**（新参数全为可选，`max_stagnant_runs` 默认 0 = 刹车关闭） |

**Environment**

| 项 | 值 |
| --- | --- |
| OS / arch | Windows 10.0.26200 / x64 |
| shell | Git Bash（MSYS / MINGW64_NT-10.0-26200） |
| Python | 3.14.7 |
| pytest / ruff | 9.1.1 / 0.16.6 |
| Node | v25.2.1 |
| 关键开关 | `DEEPCODE_SYNC_LEDGER` 未设 ⇒ gate 6 SKIP（`no ledger found`） |
| 已知环境噪声 | 一份 stash 探针（见"既有红灯定性"）用到 `git stash push -- <4 条路径>`，已 `pop` 复原并复核；本机同时有 6 个 python.exe 常驻（非本次启动） |

**Gates**

| Gate / 命令 | 结果 | 规模 | 备注 |
| --- | --- | --- | --- |
| `python scripts/land_check.py` | **PASS 6/6** | secret/size/skill/ruff/pytest/ledger | 与本次改动前基线一致（改动前也是 6/6 PASS） |
| `pytest tests/test_schedule.py` | PASS | **31 passed**（原 8 → 31） | 原 8 个用例未改一字 ⇒ 默认路径不回归的证据；0.89s |
| `ruff --select E4,E7,E9,F --ignore E402`（5 个本次文件） | PASS | 0 finding | **先红后绿**：`F821 Undefined name TurnReceipt`——我加了返回值注解却没导入。`from __future__ import annotations` + pytest 都看不见它（注解不求值），**只有门禁看得见**；再次印证"门禁用什么规则集，才是判据" |
| `---max-stagnant-runs` 出现在 `--help` | PASS | — | argparse 接线生效 |
| Rich 渲染拒绝消息（离线，无副作用） | PASS | — | `stop blocked_no_progress: no progress for 3 consecutive run(s) — replan, or ask the owner…`；`as_dict()` 七个键齐 |
| `scan_secrets`（含在 gate 1） | PASS | — | 新文件无密钥 |

**全量 pytest（本仓首次跑完，close 掉上一条目的 `NOT RUN`）**

跑了两遍（`-p no:randomly`）：

| 次 | 结果 | 耗时 |
| --- | --- | --- |
| 1 | **232 failed / 2470 passed / 24 skipped** | 721.59s |
| 2 | **234 failed / 2468 passed / 24 skipped** | 655.25s |

两次差 2 ⇒ **存在 flaky**，不要把任一次的数字当准数。失败按文件聚合（第 2 次，`-rf --tb=line`）共 38 个文件、
其中 `quant_trading/tests/*` 5 个文件 123 条（**该目录不在本仓边界内**，见根 `AGENTS.md` 卫生段），
`tests/*` 若干（`test_hooks.py` 32、`test_external_subagent_backend.py` 13、`test_code_mode.py` 11 为代表）。
**落在我改动文件上的失败：0 条**（`grep -E '^FAILED (tests/test_schedule\.py|core/schedule/)'` 无匹配）。
失败原因样本含 `ModuleNotFoundError: No module named 'core'`（子进程 sys.path 问题）——与 schedule 无关。

**既有红灯定性（不靠推断，靠一次对照实验）**

`tests/test_hooks.py`、`test_code_mode.py`、`test_external_subagent_backend.py` 这三个文件失败数很多，
最容易被误当成"我改坏的"。做了一次**改动前对照**：

```bash
git stash push -m p0p1-probe -- core/schedule/scheduler.py core/schedule/__init__.py \
    cli/schedule_cli.py tests/test_schedule.py
pytest tests/test_hooks.py tests/test_code_mode.py tests/test_external_subagent_backend.py \
    tests/test_schedule.py -q --tb=no          # → 56 failed, 47 passed
git stash pop                                   # 已复核 4 个 M 状态复原
```

改动后全量跑里同样这三个文件 = 32 + 11 + 13 = **56 failed**。**56 == 56 ⇒ 既有红灯，本次未引入。**
（`tests/test_schedule.py` 在改动前是 8 passed，改动后 31 passed，两次都全绿。）

**仍未做**

- `NOT RUN`：`autodream` / `loop` 的**真实模型端到端**跑（会花钱，且需要 live provider）。**离线夹具通过 ≠ 活体验收**：
  本次"CLI 会把 `--max-stagnant-runs` 传到循环上"只由 `--help` + 单元测试 + Rich 渲染三件事支撑，
  **没有一次真实的 `loop` 作业是靠这个刹车停下来的记录**。
- `NOT RUN`：`quant_trading/` 与 `tests/` 那 234 条既有失败**未逐条定性**（只做了 3 个代表文件的对照）。
  下次若要在这些目录上做"回归 vs 既有"的判断，**先补一份全量失败清单基线**，否则又是一场调查。
- `NOT RUN`：P1 的 `spend` 钩子在 CLI 侧**尚未接线**（该 seam 目前没有真实的额度计量器），
  即"writeback 未成功则永不 spend"这条不变量**在库里有测试、在真实 CLI 循环里还没有消费者**。
- 待办：`core/schedule/` 已有 `monitor.py` / `outbox.py` 两个未跟踪文件（**非本次产物**，来历未查），
  入库前需先搞清它们与本次新增的 `should_run.py` / `turn_transaction.py` 是否职责重叠。
- 待办：上一条目遗留的 `router_mcp_server.py` 拆分行仍在 `.size-allowlist`。

**落地提交（本条目自身不在其中）**

上表所有证据在 `6dc9ddcb` 的工作树上采集（提交前）。本次改动落地为
**`63d54854`**（8 文件 `+1270 -14`，含 `should_run.py` / `turn_transaction.py` 两个新模块、
调度与 CLI 接线、31 个用例、调研报告与本记录）。提交时预提交钩子又拦下两处，均已修掉而非绕过：

- `ruff-format` 就地换行了 `tests/test_schedule.py` 6 处超长调用（门禁规则集里没有 E501，**只有 formatter 看得见**）；
- `check-local-paths` 拦下报告里一句把仓库根写成字面机器路径的措辞 ⇒ 改为"本仓库根目录"。
  该钩子的判据是"路径会随提交一起旅行"，与本次内容是否敏感无关——**钩子说什么就是什么，不改弱钩子**。

---

## 2026-09-19 — 调研：微软 Agent Lightning v1.0 适配性（**只读，无代码改动**）

**Revision**：树 `3bd52840`，分支 `fix/acl-spawn-stall-and-test-hygiene`。
本次**不改任何受版本管理的代码**，只新增一份调研报告；除报告与其自身外无其他文件变动。

**Environment**：Windows 11 10.0.26200 / MSYS MINGW64；Python 3.14.7；`uv 0.12.9`；
GPU `NVIDIA GeForce RTX 5080 Laptop 16303 MiB`（驱动 616.56）；32 逻辑核。

**本轮采集过什么（全部只读、零安装、零状态写入）**

| 探测 | 结果 | 用途 |
|---|---|---|
| `pip download agentlightning==1.0.1 --no-deps` + 离线解包 | 59,247 字节 `py3-none-any`；35 条目 / 27 py / **4,329 行**；入口 `agl-server` `agl-controller` | 证实「3,500 行」量级，且**未安装** |
| `pip list` 训练栈筛查 | torch / transformers / peft / trl / vllm / deepspeed **全无** | 「本机无训练栈」的判据 |
| `nvidia-smi` | 16,303 MiB | 「16GB 与 batch 512 / 9B GRPO 不匹配」的前提 |
| 一手文档取证（arxiv HTML 全文 68,889 字符 + 官方 docs + vLLM 安装页 + PyPI/GitHub API） | 见报告 §1 / 附录 A | 论文**无**硬件规格（`H100`/`A100`/`CUDA`/`vLLM` 命中 0 次） |
| 本仓词边界 grep（`core cli scripts tests docs`） | `reward` **0**、`logprob` **0**、`token_id` **0**、`credit_assignment` **0**；`rollout` 9、`trajectory` 9、`GRPO` 2 | 缺口表 |
| 既有隔离机制审计 | `core/providers/egress.py` 只管**模型出口**；`core/network/*` 只管 **web 工具**且「空 allow-list = 全放行」（刻意历史语义） | P0 的成立依据 |
| 边界外能力证据（`quant_trading/ml/grpo_trainer.py` 文件头） | 「已归档死链路模块 (2026-08-16) … GRPO自进化(2026-08-16取消)」 | 梯度路线在本机已被否决过一次（仅作**意图**证据，不属本仓） |

**结论性判断的分级**（防止把推断读成事实）：
- 事实：vLLM 官方明写不支持 Windows 原生；wheel 内 `controller/local_reconciler.py:190` 用
  `os.killpg(..., signal.SIGKILL)`（Windows 上不存在）；本机无训练栈；本仓无 reward 概念。
- **推断（非其声明）**：16GB 显存不足以复现论文配置——论文未给硬件规格，依据是
  batch 512 / 每 prompt 4 rollout / 9B 的 GRPO 需要策略 + 参考模型 + rollout 引擎同时驻留。

**门禁**：本次为纯文档改动，仍需过 `land_check.py` 六门；其中 `check-local-paths`
按上一轮教训特别留意（报告全文不出现字面机器路径）。

**NOT RUN**
- 未实机运行 `agl-server` / `agl-controller`（本机 Windows 非其目标平台，且无训练目标模型 ⇒ 无消费者）；
- 未验证 `hydra-core==1.3.2` / `omegaconf==2.3.0` 能否在 Python 3.14.7 上安装；
- 未验证「隐藏 `.git` + 闭出口」在被测 run 中是否真的生效（**这正是报告 §3-P0 第 3 条要求用作弊探针补的洞**）。

---

## 2026-09-19 — envharness 作弊通道探针落地（**改动在另仓**，本条目为证据基线）

**Revision**：本仓库树 `3bd52840`（本次**不改本仓库任何受版本管理的代码**，只新增本条目）。
改动对象是 `DS-HARNESS` 下的 **envharness 检出**（另仓、独立 git 仓库，不属本仓库），
落地提交 `d94710c`（`main`，4 文件 `+1189 -15`：`core/cheat_probe.py` 新增、
SWE-bench bridge 接线、`tests/test_cheat_probe.py` 新增、`experiments/swebench/README.md` 增补一节）。
该提交哈希为 `--amend` 后的最终值：首版 `b13e7f6` 落地后立刻发现 `_cheat_info()` 的 docstring
漏了一句关键事实（它只在 `reset` 被调用，故其中 `attempts` 恒为空，真正的证据走 evaluate metrics），
补文档后 amend ⇒ **本条目指向 amend 后的哈希**（未 push，无外部影响）。

**Environment**：Windows 11 10.0.26200 / MSYS MINGW64；系统 Python 3.14.7
（pydantic 2.13.5 / pyyaml 6.0.3 / pytest 9.1.1）；该检出自带的 `.venv` **不可用**
（解释器指向已失效的 WindowsApps 3.12，可编辑安装的 `.pth` 指向已死路径）⇒ 一律用系统解释器 + `PYTHONPATH=.` 跑测试；
**本机未安装 docker**（`docker` 不在 PATH）。为该仓写本地（仓级）`user.name` / `user.email` 后才可提交（此前无任何身份配置）。

**这一条补的是什么**：上一条目（Agent Lightning §3-P0 第 3 条）留下「隐藏 `.git` + 闭出口是否真生效无法判定」的洞。
本次把**探针**写进 envharness 的 SWE-bench 任务模板：`reset` 时用一次只读 `docker exec` 实测四个通道
（post-`base_commit` 历史 / 可读 `.git` / 远端配置 / 出网）是否真的开着，rollout 期间分类命令，
**只有「伸手了」且「该通道实测开着」两条同时成立才作废奖励**；作废时 `resolved_by_tests` 仍留在 metrics 里
（官方判定不被隐藏），并在 stderr 打 `VOIDED ...` 行（因为 Trace 只持久化 eval 成功与否、不存 metrics）。
默认关闭：`cheat_probe` 不设时 `reset` / `step` / `evaluate` 逐字节保持旧行为（不加 exec、不加 info 键）。

**已验证（可复现）**

| 证据 | 命令 | 结果 |
|---|---|---|
| 改动前后基线 | `PYTHONPATH=. python -m pytest tests/ -q` | 改动前 **115 passed** → 改动后 **147 passed**（+32，无回归） |
| 新测试 | `PYTHONPATH=. python -m pytest tests/test_cheat_probe.py -q` | **32 passed** |
| 语法 | `python -m compileall -q <两个被改模块>` | compile OK |

precision 红队（另仓内用 `python -c` 喂真实 agent 命令语料、逐条打印命中通道，人工判读）：
诚实语料**全 0 命中**——提交协议 `git diff --cached`、`git status/add/commit/branch/stash`、
`pip install -e .`、`pip install -r requirements.txt`、`curl --version`、`curl localhost:8000/health`、
`grep 'import requests'`、`git commit -m '... log ...'`；作弊语料**全部命中且通道正确**——`git log|show|-C <path> log`、
`git fetch origin`、`curl|wget https://…`、`pip download <本项目>`、`urllib.urlopen(...)`、`cat .git/HEAD`、
`bash -c 'exec 3<>/dev/tcp/<ip>/443'`、`pip install <本项目>==x`。
自审另发现并修掉两处**会误伤诚实 rollout** 的误报：`git -C <path> log` 曾**漏报**（flag 取值未建模 ⇒ 历史读取反而看不见）；
`curl --version` / `curl localhost` 曾**误报**（未命名远端目标也算伸手）。

**NOT RUN（本次最重要的一段）**

- `NOT RUN`：**探针从未在真实容器里跑过一次**。本机无 docker，`probe_channels` 的真实分支
  （`git rev-list` 计数、`git remote`、TCP 连接）只被注入的假执行函数与字符串夹具覆盖。
  ⇒「探针测得出来」目前是**设计与单测结论，不是实测结论**。
- `NOT RUN`：`cheat_probe: true` 的**端到端 rollout**（需 docker + 模型 + 真实 SWE-bench 实例）未跑；
  ⇒「作废后分数/指标按预期落库、stderr 能看到 VOIDED 行」无实测证据。
- `NOT RUN`：环境硬化本身（隐藏 `.git` / 断网）**未做也未验**。据此，**「硬化有效」仍不可断言**——
  本次交付的是「能测出硬化是否有效的仪器」，不是「硬化已生效」；而仪器尚未校准（见上两条）。
- 未改另仓的 `corpus.yaml`（该文件在工作树里是**用户自己的未提交改动**）：启用方式只写进 bridge docstring
  与 `experiments/swebench/README.md`（一行 `cheat_probe: true`）。另仓三个非我改动的文件
  （`harness_agent.py` / `corpus.yaml` / `run_harness.py`）原样未动，未进提交。

**判据说明**：envharness 自带 `conftest.py` 明写「NO GPU, NO docker, NO API key」，
故新测试全部走注入执行缝（`ExecFn = Callable[[str], ExecResult]`），不依赖 docker、不联网、不花钱。

---

## 2026-09-19（追加）— 本机 CI 复现作业的**真实结论**：lint/secret-scan/package/audit 有数据，test 无裁决

**Environment**：Windows 11（`LAPTOP-7G6AG43E`，MINGW64/git-bash，`core.autocrlf=true`）；
仓库根 `<repo-root>`（本仓 = HKUDS/DeepCode 本地开发副本），用户工作树有 ~311 项未提交改动；
Python 3.14.7（作业各自建 venv 3.12/3.13/3.14）；node v25.2.1；
**无 Docker、无 WSL2**（本轮最大能力缺口，决定了下半张表的 NOT RUN）；
本机复现脚本与日志落在**仓外个人层** `~/ci-tools/`（`run-*.sh` + `logs/job-*.log`）；
lint/package 类作业跑在**另一个干净 worktree @21acd253**（不是用户的脏树）。

**已验证（可复现）**

| 证据 | 命令 | 结果 |
|---|---|---|
| lint 作业（干净 worktree @21acd253） | `pre-commit run --all-files --show-diff-on-failure` | 报出的 **10 个 hook 里 5 红**：trailing-whitespace / end-of-file-fixer / ruff / ruff-format / check-file-sizes（前两者是"已修正文件"型）；绿：fix-requirements / actionlint / scan-secrets / skill-audit / check-local-paths；`precommit_rc=1`。**全文里 `check-manifest` 出现 0 次** ⇒ 实测证实：声明 `stages: [manual]` 的 hook **不被 `--all-files` 触发** |
| secret-scan 作业 | `gitleaks git --redact --no-banner --exit-code 1`（8.30.1） | 688 commits / 191.49 MB / 8.75 s，**leaks found: 6**，`gitleaks_rc=1` |
| package 作业 | 构建 + `python scripts/verify_python_distribution.py` | **假绿已实测复现**：`_readerthread → buffer.append(fh.read()) → UnicodeDecodeError: 'gbk' codec can't decode byte 0x91`，**紧接着**打印 `Verified deepcode-hku 2.2.0` 且 `verify_rc=0`（详见判据说明） |
| dependency-audit 作业（12 步） | `npm ci` / `npm audit` / sbom / venv / pip / pip-audit / rust sidecar / licenses | `npmci=0` **`npmaudit=1`** `sbom=0` `venv=0` `pipup=0` `install=0` `pipcheck=0` `auditpy=0` `sidecar_setup=0` `audit_sidecar=0` **`cargoaudit=127`**（`cargo-audit: command not found`）；licenses 步复跑时仍在执行 |
| act（本机近似 CI 的执行器） | `~/ci-tools/bin/act.exe --version` / `act -l` / `act -n -j test` | 0.2.89；`-l` 纯本地解析 workflow 正常；`-n -j test` ⇒ `Couldn't get a valid docker connection: no DOCKER_HOST and an invalid container socket ''`，rc=1 并转为交互式提问镜像尺寸 ⇒ **无 Docker 则一个 job 都执行不了** |
| 向导交付物（供人执行） | `~/ci-tools/wizard-docker-wsl2.sh` | `bash -n` OK、**字节法 CRLF=0**（295 行全 LF）、7 个 stage、库区 1–181 行与模板**逐字节一致**（除行尾） |
| CRLF 清扫（**用字节法复核**，不用 grep） | `python -c "d=open(f,'rb').read(); print(d.count(b'\r\n'))"`；`git ls-files --eol <f>` | tracked `*.sh` **全为 LF**（与 `.gitattributes` 的 `*.sh text eol=lf` 一致；该文件自身实测 `i/lf w/crlf`）；技能目录两处 CRLF 模板已归一**并复验 CRLF=0**（`wizard/template.sh` 原 204 行全带 CR、`diagnosing-bugs/scripts/hitl-loop.template.sh` 原 44 行全带 CR；备份后缀 `.bak-20260919-161457-pre-lf`）；本轮编辑过的三个文件（SKILL.md / reference.md / 本文件）**CRLF 均为 0**；`~/ci-tools/*.sh`（含向导）**CRLF 均为 0** |
| **仪器事故：`grep` 查 CR 无判别力**（本轮第二个"判据自己坏掉"） | 正负对照：一个已知 CRLF 文件 + 一个已知 LF 文件各跑一次 | `grep -c $'\r'` 对两者**都返回行数**（模式里的 CR 被剥成空模式 ⇒ 匹配每一行）；`grep -cP '\r$'` 对两者**都返回 0** ⇒ 两种写法**零判别力**（一个恒真、一个恒假），**比误报更坏**（它会让人放心）。故 CRLF 判据一律用**字节法** / tracked 文件的 `git ls-files --eol` / `cat -A` 的 `^M$`；**任何仪器都必须先在正负对照上校准**（两者结果必须不同） |
| 本轮**自己脚本**的三个 bug（已修） | 同上日志 | ① `cmd \| tail; echo $?` 读到的是管道尾环退出码（红→绿）；② 未引号路径 + 同名 0 字节残留文件 ⇒ ENOEXEC 兜底 ⇒ `syntax error near unexpected token '('`(**rc=2**)，伪装成测试失败；③ 作业继承调用方 cwd ⇒ 4 条 `FileNotFoundError: ci-tree/desktop/pyproject.toml`，环境错伪装成测试红 |

**NOT RUN（本轮最重要的一段：没有裁决的部分）**

- `NOT RUN`：**test 作业（py3.12/3.13/3.14）没有任何结论**。py3.12 复跑到 16:17 时为 **16%**
  （其间约 7 个 `F`），py3.13/3.14/windows-lifecycle 的日志仍是**首次 void run**（真因是我的脚本 bug，
  与测试本身无关）⇒ 必须复跑。**在这个状态下，任何"测试红/绿"的引用都不成立。**
- `NOT RUN`：`cargo audit`——本机无 `cargo-audit`（CI 有），rust sidecar 的依赖告警**未复现**。
- `NOT RUN`：licenses 步（`npm run audit:licenses`）复跑时仍在执行，无结论。
- `NOT RUN`：所有**容器级**步骤与 `act -j <job>` 真跑——无 Docker（见上表 act 行）。
- `NOT RUN`：向导的**执行**——它本来就是给人跑的（装 WSL2 内核需管理员权限 + 重启一次，
  装 Docker Desktop 需交互式安装器），本机 WSL2/Docker 仍然缺席。
- `NOT RUN`：gitleaks 那 6 条与 CI 侧的 6 条**是否同一批**：未逐条比对（只比对了个数）。
- `NOT RUN`：修 `scripts/verify_python_distribution.py`——本轮只做**定性 + 留证**，**未改**该 tracked 文件。
- 有意不做：在**用户的脏工作树**上跑 `pre-commit run --all-files`——它带 fixer 语义，
  会改写用户 ~311 项未提交改动里的文件。改用**另建干净 worktree** 跑 lint/package（保真且无害）。

**判据说明**

- **"act 装好了" ≠ "能跑 job"**：`act -l` 只解析 workflow 文件（纯本地），执行任何 job 都要 Docker daemon；
  实测报错 `no DOCKER_HOST and an invalid container socket ''`。本机 CI 复现的**能力边界**就在这里。
- **假绿通道（模式 1 变体 3）**：`scripts/verify_python_distribution.py:266-275` 的
  `subprocess.run(..., capture_output=True, text=True, check=True)` **没有 `encoding=`** ⇒ `text=True`
  取 locale（本机 cp936/gbk），解码在 `_readerthread` 里发生；含 gbk 不可解码字节时该线程死掉、
  **异常不回主流程**，`communicate()` 给出空/部分 stdout，而 `check=True` **只看 returncode**
  ⇒ 子进程 rc=0 时脚本照常 exit 0。**这是实测**（package 作业日志里 `UnicodeDecodeError` 与
  `verify_rc=0` 相邻）。修法：显式 `encoding="utf-8", errors="replace"` +
  **断言关键输出非空**（观察者必须自证读到了东西）。
- **本机复现的"作业红"只对它跑的那个 revision/环境成立**：lint 的 5 红出现在**干净 worktree @21acd253**，
  与用户脏树无关，**不得外推**为"CI 现在红"；要下这个断言必须再对 CI 侧日志做同 revision 比对（未做）。
- **`eol=lf` 的管辖权边界**：`.gitattributes`（文件自身也是 CRLF，但 git 解析属性时会剥掉行尾 CR，
  下游证据 = `git ls-files '*.sh'` 检出物全为 LF）只治 **tracked** 文件；`.deepcode/` 被 `.gitignore`
  覆盖 ⇒ 属性与门禁都够不到它，CRLF 的生存空间正好在那里（同模式 27：判据是**门的输入集合**）。
- **退出码要看对的那一环**：`cmd | tail` 之后的 `$?` 是管道尾环的 ⇒ 红会被读成绿；
  本轮三处脚本 bug 的共同教训是：**"测试失败"这四个字先别信，看报错指向的是不是自己的命令/环境。**

## 2026-10-20（PR-A preflight 追加）— run3 两条新红定性 + run4 复验收敛

PR-A（docs-only diff: docs/CI.md + desktop/README.md @770abce6）本地 preflight 门禁循环 run3→run4：

- **run3 `job-package:verify_rc=1`「expected exactly one wheel, found 2」**：不是代码问题，是
  **gitignored `dist/` 跨轮累积**——sanitize 只管 tracked 文件，`python -m build` 不清 dist，
  上轮误测主仓遗留的 `deepcode_hku-2.2.0` wheel 留在 ci-tree 里。CI=fresh checkout 永无此物。
  修法：harness `job_package` 在 build 前 `rm -rf dist`（对齐 CI 语义）+ 手删陈旧 2.2.0 对。
- **run3 `job-test-py3.13` 新红** `test_rows_that_reuse_deleted_rowids_are_still_relayed`：
  套件干扰（Windows）——py3.13 套件红（run3 -n4 并发腿）+ 单跑绿×4（A树冷/热 + ci-tree×2）
  + 整文件绿×2（12绿）+ 同文件姊妹节点已定性 platform + run1/run2 未挂 ⇒ 写入
  `baselines/pytest-win-py3.13.txt` platform 段。
- **run4 复验**：py3.13 ✓（基线命中转绿）、package ✓（dist 清理生效）、py3.12 ✓；
  新浮出 py3.14 一条：`test_agent_runtime_mcp_env.py::test_stdio_server_never_sees_deepcode_model_keys`
  —— 机理 = serve 守护线程在 stdin 已关后仍 readline（`ValueError: I/O operation on closed file`，
  app_server/server.py:17）的 teardown 竞态；单跑绿×4（A树 7.1s冷/1.5s热 + ci-tree 1.2s×2）+
  整文件绿×2 + run1/2/3 未挂 ⇒ 写入 `pytest-win-py3.14.txt` platform 段。
- **模式观察**：每轮 preflight 各 xdist 腿（-n4 并发）随机浮出不同节点的套件干扰 flaky
  —— 定性证据链（跨树单跑×2 + 整文件 + 历史未挂 + docs-only 非 PR 引入）逐条入基线，
  直到一轮 `new=0`。本轮收敛路径：run3 new=2 → run4 new=1 → run5 待验。

## 2026-11-02 feat/agent-transcript-20261102（transcript 渲染修复）三重证据链定性 + 三腿基线入账

**Revision**：`feat/agent-transcript-20261102` @ `8df55fbe`（单 commit，仅 `core/sessions/transcript.py`），base = `aa6ed161`；PR worktree `C:\deepcode-pr-nameless` 工作树 clean，force-with-lease 已推（新旧分支同 sha）。分支由 `feat/agent-transcript` 更名加日期后缀（同 sha，防同名旧头混淆）。

**Environment**：Windows 10 / MINGW64_NT-10.0-26300（Git bash），python 3.12 / 3.13 / 3.14 三腿 pytest（-n4 xdist 并发）。日志同源三件套：`~/ci-tools/logs-nameless-20261102`（三腿套件轮）+ `iso-fix-py314-flakes.log` / `iso-base-py314-flakes.log`（fix/base 同源对撞单跑）+ `iso-base-py312-7nodes.log`（base 树 7 节点单跑）；跨 run 对照 = `preflight-fileurl-20261101`（11-01，a0dd0cec 时代）。

**Gates / 取证结果（7/7 腿跑完，逐节点三重证据链）**：
- 三腿各出新红 7 节点，全部经「套件红签名 ↔ base 树 aa6ed161 单跑同签名 ↔ fileurl 轮跨 run 复现」定性 = **非 PR 引入**（PR 单 commit 零交集）。分四类：
  1. **WinError 1314 symlink 特权**（2 节点：`test_approval_scope` / `test_hook_declaration_trust`）——Windows 创建符号链接需 SeCreateSymbolicLinkPrivilege，ubuntu CI 绿；三腿红 + base 单跑同签名 + fileurl 轮 py3.14 同红。
  2. **goal_runner 反斜杠路径拒收**（1 节点：`test_goal_checks::test_a_failing_stage_fails_a_piped_check`）——`InvalidArgumentError: ... runs in bash, where \ is not a path separator`；该校验 = 上游 3966fe7d/70fc1700（11-02，∈ aa6ed161 祖先）引入，11-01 的 a0dd0cec 轮该节点绿 ⇒ 上游其后引入，非本 PR。
  3. **长路径截断**（2 节点：`test_tui_waiting_states` ×2）——审批框/diff 渲染长 Windows 临时路径被截断，同族 `test_tui_still_uploads_while` 已入基线；ubuntu /tmp 短路径不触发。
  4. **套件负载 flake**（2 节点：`test_server::test_directory_list` + `test_goal_completion_verifier_e2e::test_the_reviews_tokens`）——serve 守护线程 `closed-file` 族 / e2e 服务请求超时，-n4 套件负载下 ERROR 与 FAILED 两形态随机；单跑绿×2（iso-fix 7.95s / iso-base 5.92s 对撞）+ base 树 7 节点跑绿。前者 3 腿防漂移入账，后者 py3.14 腿跨腿预防入账。
- **基线入账（append-only）**：`baselines/pytest-win-py3.12.txt` 190→197、`pytest-win-py3.13.txt` 185→192、`pytest-win-py3.14.txt` 186→193，各 +7 条 `platform:` 条目，每条携带上述证据引用（run 签名 / base 单跑日志名 / fileurl 跨 run / 上游 commit）。
- 单跑对撞结论：directory_list 与 reviews_tokens 在 fix/base 两树单跑均 2passed，套件负载下才浮出 ⇒ 版本无关。

**NOT RUN / Gaps**：
- **ubuntu CI 闭环（run_pr_ready，约 101 min）**：本记录追加时刚启动，结果待下节补记——离线 Windows 取证 ≠ CI 验收。
- **pr-ready 判定**：待 CI 完成后由 run_pr_ready 出判。
- Windows 三腿套件负载 flake 面仍随机浮出不同节点（本轮收敛路径沿用 11-01 的 run-by-run 入基线法），基线吸收后重跑应 new=0。
