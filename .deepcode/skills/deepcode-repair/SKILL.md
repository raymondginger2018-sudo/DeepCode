---

name: deepcode-repair
description: >-
  DeepCode 基础设施修复总纲 —— bash/SDK/MCP server/CLI 核心模块/引擎等 DEEPCODE 自身基础设施的修复方法论 + 强制沉淀更新机制。Use when
  修复 DeepCode 自身（bash 工具、SDK、MCP server、CLI、引擎）报错/崩溃/卡死/死锁，或用户说 "修一下"/"又挂了"/"报错"/"卡死"/"崩溃"/"假死"/"修复"。
  另含小脑/记忆链路故障：静默全丢、钩子超时、配置写死绝对路径、同一组件多副本分裂、子进程孤儿、ollama 驻留/上下文、共享表污染、预算裁剪层、门禁失真（在磁盘上却不在仓库里）、编码崩溃。触发词：记忆没沉淀、
  小脑失忆、钩子没生效、会话开始很慢、DSH 起不来、plugin tree failed、内存占用高、常驻显存、改了配置没生效、检索结果被污染、门禁红不知是不是自己搞的、skill apply
  被门控拦下/回滚、同一组件多份副本、canonical 改完别的宿主还是旧行为。resume 报 400、换模型报错、模型名不支持、切换模型后会话停了、长会话压缩失败（Compaction did not reduce）、压缩后无法继续发消息。
version: 2.9.59
version_history_note: |-
  2.9.0 = 门禁"存在≠在仓库里"（模式 28：跟踪态 + 棘轮）+ 模式 1 locale 变体（text=True 按 cp936 解码中文 diff 即崩）+ 落点断言必须机械可执行；2.9.1 = 台账门接进 land_check 第 6 道（无台账时 [PASS]+[SKIP]，不许空转装绿）+ 模式 1 变体 2（报错路径的编码崩溃，failure report 必须先活）；2.9.2 = 模式 28 补第四问（钩子框架自己也从没跑起来：migration-mode 的 .legacy + 离线 SKIP）+ 假绿第二型（门看 index 不看工作区；pin 的工具版本 ≠ 本地版本）；2.9.3 = 模式 29（Skill 门控 rollback 的诊断：先读 skill_gate_runs 证据表再下结论；「未跑的门」不许记成「通过」；force⇒trust 永不为 trusted）；2.9.4 = **更正 2.9.3 里的错误因果**（propose 跑的是 qwen3:14b 不是 qwen2.5:3b；兜底话术真因是格式契约脆弱：全角冒号 IndexError 抛穿、加粗/编号落兜底）+ 新增「别拿代码注释当运行时事实」四层判据阶梯（该模块 9 处陈旧注释全在注释里，无一处可执行）；2.9.5 = 模式 30（CRLF 行尾让 bash 脚本「跑到最后一行才死」，`bash -n` 检不出；且 CRLF 只可能活在 gitignore 覆盖的技能目录里——`.gitattributes` 的 `*.sh eol=lf` 够不到那里）+ 模式 1 变体 3（**观察者自己瞎了却报绿**：`text=True` 无 `encoding` ⇒ 读取线程 `_readerthread` 按 gbk 解码崩、异常不回主流程、`check=True` 只看 returncode ⇒ 已实测复现「UnicodeDecodeError 紧接着 verify_rc=0」）+ 常见坑三条（管道吞退出码 / 未引号展开撞同名残留文件 ENOEXEC rc=2 伪装成测试红 / 作业脚本依赖调用方 cwd）；2.9.6 = **模式 31**（构建/部署描述文件是「布局的过期快照」：仓库展平后源码树变了它没变，且活在 gitignore 里 ⇒ 门禁输入集合里没有它，可以坏很久而无任何红灯；上下文白名单落点选 `<dir>/Dockerfile.dockerignore` 以完全不碰上游；**只有 `--no-cache` 才算绿**——缓存命中会把上一版上下文里的宿主 `.pyc` 留在层里、重建照样报绿；`transferring context` 只报**增量**、不能当体积证据，反证要用"COPY 全重跑 + `pip install -e .` 成功"）+ 常见坑一条（Docker 的「**父目录命中即不再深入**」：`!tools` 会把 16GB 全带回来，必须三段式回填）；2.9.7 = **模式 32**（编排层的三种「静默绿」：① detached 的 **stdio** 服务 + 重启策略 `unless-stopped` = **静默重启循环**——退出码是 **0**、日志全空、`status=running` 骗人，判据只能是 `RestartCount`/`lastExit`，修法是打开 `stdin_open`（附反向对照：无则 25s 内重启 8 次，有则 0 次且 healthy）；② 容器化 headless agent 有**两道必须显式开的门**：工作区信任 + 工具权限（`ask` 模式在无人环境等于拒绝）⇒ 调用式必须是 `exec --trust --access full-access`；③ 状态目录 `~/.deepcode` **不挂卷** ⇒ 每个容器都是新机器、CLI 明示的「记住该路径」静默失效，挂 named volume 后"删卷三连"实测通过）+ 容器/宿主依赖版本漂移（`requirements.txt` 无上界 pin ⇒ 容器 `httpx2` 2.13.0 比宿主 2.12.0 新，排查活体故障时必须写进环境）；2.9.8 = **模式 33**（把间歇故障判成「偶发」就收工 —— 真正的判据是**共变量**：本例 400 与「本轮是否吐 thinking 轨迹」100% 同向，而该信号本就在同一份日志里；「同码」要按同路径逐文件 sha256 **证**、不能靠「刚构建过」的直觉证无，**n=1 的跨环境对比不是对照**；契约要**直连 API 正负对照**测（缺字段 400 / 空串 200 / 非空 200 / 缺字段+disabled 200）而不是读代码猜；修复分两层验 —— 单测证「决定」、拔 wire 抓 `Client.send` 证「送达」，且抓到的样本必须命中旧的必挂形态；新测试的判别力靠「把条件翻回旧语义必须变红」）+ 常见坑一条（`httpx2` 是**别名包**：装上后进程级 `import httpx` 解析到它 ⇒ 容器 httpx 2.13.0 vs 宿主 0.28.1 —— 与故障无关但必须写进环境）+ 2.9.10 = 补全 **desktop-ci replay**（quality 11 步 + bundle 4 步，此前是明示 NOT RUN 的缺口）：CI 的绿有两条本机不继承的前提 —— **job 级 `if:` 范围门**（不匹配即整个 job 跳过、workflow 仍报 success = 空转绿 ⇒ replay 默认按 workflow_dispatch 强制放行并打印跳过路径）+ **matrix 平台门**（4 条腿只剩 Windows/nsis，其余显式 SKIPPED）；`tauri build` 的 `os error 5 / never executed` 是**杀软锁新落盘 build-script exe** 的瞬时故障（判据 = 同命令立刻重跑是否稳定复现，实测后两次全绿且产出 27.9MB setup.exe）⇒ 给一次重试、两次 rc 都打印；**CI 里无害的副作用到工作树就是污染** —— `tauri build` 把 tracked 的 `desktop/src-tauri/Cargo.toml` 以 LF 重写（内容逐字节相同）⇒ `core.autocrlf=true` 下 status=M 而 git diff 空，故作业前后快照 `git status --porcelain` 做 diff、**只报告不自动还原**；2.9.11 = 新增 **preflight 一键**（= all + 范围门 + bundle，末尾一行 `PASS` / `KNOWN-RED` / `FAIL`，FAIL 与未放行的 KNOWN-RED 退非 0）+ **已知红基线** `known-reds.txt`（每行 glob 匹配 `<日志名去.log>:<rc键>`；只把 FAIL 降级成 KNOWN-RED、**默认仍退 1**，须 `PREFLIGHT_ALLOW_KNOWN_RED=1` 才退 0 ⇒ 基线是为看清"有没有**新**红"，不是把红洗绿）+ 秒级沙盒自测（6 场景 7 断言全 OK）+ 真机整轮 9 作业 1535s 落证（`rc0=23`，5 条红经同 harness 历史日志定性为**既有红**）；两条实测教训 —— ① **喂错分隔符只给「更绿的答案」**：`scripts/desktop_ci_scope.py` 的契约是 **NUL 分隔**，喂换行分隔的路径名它**静默**返回 `desktop_changed=false`（我据此误判"CI 会整个跳过 desktop 作业"，同一份 diff 换 `-z` 立刻翻 true）⇒ 复现 CI 必须**同协议**、输出异常要**显式告警**不许静默兜底；② **`$(...)`/管道 = 子 shell**，`PREFLIGHT_STATUS` 传不出来（自测 C 假 NG 的真因）⇒ 取退出码只能 `> log; echo $?`；另：跑前日志先 `.stale` 改名（否则"本次没跑出来"被上次的绿顶替）、**脚本运行中别改它**；2.9.12 = **模式 34**（重放 harness 对上游的忠实度会**静默过期**：上游 2026-09-09 把 `scripts/desktop_ci_scope.py` 改名 `scripts/ci_scope.py`、输出从 1 行变 2 行（多 `runtime_changed`），而 harness 硬编码旧名 + 拿**整段输出**做等值匹配 ⇒ 每次都静默落到「输出不合预期 ⇒ 保守 true」，白跑 desktop+bundle 约 40 分钟而**一个红字都没有**；修法 = 按存在性自动选名 + 逐行取 key=value + 失败时把**可读原因**（脚本崩 / 输出怪 / 未给基线 三分）打进日志）+ **模式 35**（Windows 计划任务的「假绿 + 假故障」两副面孔：`/TR` 路径含空格未加内层引号 ⇒ 任务 XML 变成 `<Command>C:\Users\Raymond</Command>` + `<Arguments>Ginger\...` 被空格切成两段、`LastTaskResult=2147942593`（0x80070001）而**日志文件根本没生成**——「成功创建」「成功：尝试运行」都是假绿，判据必须交叉验证「结果码 **和** 产物在不在」；`.cmd` 必须 CRLF 且要 `.gitattributes` 的 `*.cmd text eol=crlf` 钉住，否则 git 把它转 LF 入库、新克隆上失效；取证 = `git ls-files --eol`）+ 新增 `doctor` 体检（**恒退 0：体检不是门**，接进判定链只会制造新的假绿；查工具链 / TREE 干净度与 TREE↔REPO 同步 / editable 指向哪棵树 / CI↔本机作业覆盖度 / 范围门实跑 / banner 内嵌步骤名↔CI 步骤名的词面漂移）+ `TREE=`/`LOGS=` 可覆盖（默认值逐字节回退；**日志独占正是 `.stale`/`.rc` 判定的前提**，并发共用 ⇒ 判定失真）+ `upstream-health.sh` 周检（作业清单基线 `upstream-jobs.txt` + 每周一 09:30 计划任务，实测 `LastTaskResult=0`）+ 两条**实测更正**（①「子进程跑错树（混血树）」假设**被否证**：`SERVICE_WORKING_DIRECTORY = Path(__file__).resolve().parents[1]` ⇒ cwd 由**导入它的那棵树**派生，`PYTHONPATH` 对这类用例是 no-op（A/B 5.37s vs 8.11s），只有 `service_environment()` 整体替换 env 的注册路径才依赖 editable 指对 ⇒ **不发任何 PYTHONPATH 改动**；② `--log-file` **不是**上游 bug：`service_command()` 传的是**裸** `--log-file`、argparse 是 `store_true`，那个路径是我自己多传的）+ 常见坑三条（**跨 revision 比失败集没有信息量**：89 vs 108 的真因是两次跑的不是同一个 commit ⇒ 有效 A/B 必须先建同 revision 对照树；`git worktree add` 只写 `.git/worktrees/` 元数据、被检仓库 `git status --porcelain` 计数不变（313→313 实测）⇒ 零污染约束下也能开对照树，但**落在另一个仓库内部**的 worktree 目录必须进那个仓库的 `.gitignore`；**「更保守的兜底」也是一种静默失效**：fail-open 到 true / 跳过 / 重试，方向上"更安全"所以没人会去查，但它让正确性**永久降级**而只留一行 INFO）；2.9.13 = 同轮追加两条常见坑（**PR 价值要按内容取证**：逐路径 sha256 + `base..tip` 提交数 + 实质新增行在上游的缺失数 —— 别用标题/作者/日期/ahead-behind 判断；**未声明的测试插件 = 环境相关假绿**：`tests/test_tui.py` 的 `@pytest.mark.asyncio` 测试在只装声明依赖的环境里函数体**一行都没跑**，套件照样绿）+ 一条**自查更正**（**skill frontmatter 是 YAML 裸标量**：我把 CLI 回显原文抄进笔记时带了半角冒号加空格 ⇒ 整块 frontmatter 解析失败，肉眼完全看不出；判据 = 每次改完必须真的跑一次 `yaml.safe_load`，而不是"看起来没问题"）；2.9.14 = **更正 2.9.13 的「未声明的测试插件 = 假绿」结论**（两分句皆被实测否证 —— 包元数据在 setup.py，extras_require 的 test 项自 2026-08-02 起就声明 pytest-asyncio，requirements.lock 钉 1.4.0、CI 装的正是它；且 lock 钉的 pytest 9.1.1 上缺插件实测是 **2 failed / rc=1** 而不是绿。真教训 = 「查声明文件别只查 requirements.txt」；同模式 18 的同一陷阱本台账第 32 行踩过一次、且只在 reference.md 更正过 ⇒ 本 skill 里必然复活）+ **PR 价值按内容取证第二课**（把「未声明插件」当理由的那 83 行改法里，实测真正有价值的是**另外两个 hunk** —— resume 用例改比 short_path 折叠 ~、ctrl_c 用例 stub 掉 patch_stdout 避开 Windows 的 NoConsoleScreenBufferError；上游 CI 的 Windows 腿是**手挑文件清单**、不含 tests/test_tui.py ⇒ 这两个红在 CI 里完全不可见）⇒ 同一 base 干净对照树 + 完整文件 A/B 逐个 hunk 定性，只提交有实测依据的 hunk 并删掉错误注释（实测 上游 2 failed/57 passed → 分支 59 passed/rc=0）+ 一条实测教训（**历史结论会随后续环境变化过期** —— reference.md 2026-09-14 记的「本机没装 pytest-asyncio」当时为真、后来本机装上了 1.4.0，沿用旧结论会得出相反判断；A/B 必须当轮实测并把版本写进证据）；2.9.15 = 同轮追加四条常见坑（**证据槽位是单槽** —— harness 的 `.stale` 用 mv 覆盖，连跑两轮就把上一轮的 job-test 日志顶掉，要长期留证的日志别放默认 LOGS 槽，否则「有历史日志可比」这个前提**静默消失且现场无任何报错**；**FAILED/ERROR 判据要精确到形态** —— 被捕获的日志行也以 ERROR 开头，`^ERROR ` 会把日志行算成测试错误，须用 `^(FAILED|ERROR) tests/.*::`，同族宽判据 `grep test_tui` 会命中 `test_tui_thread_client.py`；**同 revision 的多腿互为对照**是最省力的有效 A/B；**「无新红」只保证没有新增的 job 级红**，job 内部失败集仍会抖动，须另行差集定性）; 2.9.16 = 本轮（上游 #151 拖拽分隔条）五条实测教训 —— ① **Node 25 起 `--experimental-webstorage` 默认开**，自带 `localStorage` 抢在 jsdom 之前装进 globalThis ⇒ 本机前端套件整片红（实测报错 `localStorage.clear is not a function`）而 CI（Node 22）全绿，本机跑 `desktop/` 测试要 `NODE_OPTIONS="--no-experimental-webstorage"`；② **仅大小写不同的文件名**在大小写不敏感 FS 上让 tsc 报 TS1261/TS1149/TS2305（形态是**模块解析失败**、不是「文件重复」），Linux CI 撞不到 ⇒ 命名必须唯一到大小写；③ `deepcode-agent-sdk` 对**单次畸形输入**（lone surrogate U+DC92 写 SQLite 事件表）抛穿主循环 ⇒ **整个 MCP server 消失、工具面 100% 不可用**（模式 1 写入方向变体；本轮未修源码、只绕过）；④ **测试全绿 ≠ 契约没破**：283 个前端测试 + 三门前端门全绿，独立两轴评审仍报出「组件里的**第二条 appearance 写入路径**（拖拽预览每 pointermove 全量重刷主题）」与「拖拽的尺 ≠ 显示的尺」，且评审 4 条里**2 条经回代码核验不成立/越界** ⇒ 评审是必做步骤、但结论必须先核验判据（模式 27）；⑤ **哨兵值陷阱**：持久化值 `100` 是「跟随容器」（`min(820px, 100%)`）不是「更宽」，在 >820px 窗口上 100 比 99 **更窄** ⇒ 像素→值必须用实测渲染尺寸做**增量映射** + 把哨兵排除出可拖域（[40, 99]），且无位移的释放**不许提交投影值**（居中布局另需确认百分比基准 —— 句柄锚 `.workspace`、列居中于 `.conversationScroller` 的内容盒，经典滚动条 8px 造成最多 4px 常量偏移）; 2.9.17 = 本轮（#151 推送 / 开 PR 到上游）三条实测 —— ① `git push` 直连**卡满 300s** 超时 ≠ 凭据问题（`github.com`=000、`api.github.com`=200、`codeload.github.com`=301 的**域名级分流**；本地 `127.0.0.1:7890` 代理用 `-c http.proxy` **按命令注入**即成功，不动全局配置）② **fork PR 的 CI 判据选错就必得假结论** —— `actions/runs?head_sha=<sha>` 对 fork PR 恒返回 0（看着像「CI 根本没跑」），真相在 `commits/<sha>/check-runs`（同一时刻 11 个 run 在跑）③ 无 `gh` 时的 REST 开 PR 手法（token 从 `git credential fill` 取、日志只留 len/prefix；先读 `default_branch` 别硬编码；开前按 `head=<fork-owner>:<branch>` 查重）+ contents API 列出的文件名带 `\r`（CRLF 仓库）⇒ 拼 URL 会静默 404/空响应; 2.9.18 = **更正 2.9.17 与 2.9.16 的一次静默数据丢失**：本字段原是**单行裸标量**，而文本里的「空格 + #」（`上游 #151`）在 YAML 里**起注释** ⇒ 解析器在「上游」处静默截断，2.9.16 整段与 2.9.17 的全部**从未进入 metadata 值**，而 `safe_load` 照常成功、文件肉眼完好。已改为 **|- 字面块标量**（块内 # 是字面量，免疫此类截断）；判据升级为**内容断言**（`endswith` 本轮刚写的那段 + 关键 token 存在性；实测 value len 8164 / endswith True）—— 「safe_load 没抛」**不足以**证明值完整；2.9.19 = 本轮（上游 #155 字体可用性探测，desktop 前端）四条实测 —— ① **`document.fonts.check()` 回答的是「能不能渲染」而不是「装没装」**：缺失族照样走 fallback，真引擎（Edge/WebView2 153.0.4234）实测从 Windows 注册表扫出的 39 个族**全为 true**（含哨兵 `__Absent Font 12345__`，一致率 **0/39**）⇒ 用它做「已装字体」判据等于常真；可用替代是 `new FontFace(n, \`local("…")\`).load()`（装了就 resolve、没装就 `NetworkError`，实测 17 候选恰好报出本机真实存在的 6 个；对照：canvas 宽度法 36/39 且假阳性 Roboto/Helvetica、`queryLocalFonts()` 需用户手势+权限因此无法支撑挂载时填充）；② **测试替身把「假设」写死 = 缺陷的隐身衣**：旧测试用假 `document.fonts.check` 编码了「它会报告缺失」这个**假设**，于是「下拉列出全机所有族（装没装都列）」这一缺陷**长期全绿**（本轮最强教训，判据 = 替身必须复刻**实测**行为、且要有断言把**不许回退的旧路径**钉死）；③ **Windows 字体注册表是「字体文件」注册表**（键是厂商标签）⇒ 不能当「族名」oracle：`Cascadia Code Regular` 是 `CascadiaCode.ttf` 的 *full name*（族名 id1 是 `Cascadia Code`）、`SegUIVar.ttf` 的 id1 是 `Segoe UI Variable` 却**不可解析**（系统只暴露光学尺寸 `… Text`/`… Display`）⇒ 初版对账 15/17 的 2 行「不一致」**是 oracle 的命名问题、不是探测器错**（拿它当判据会把正确实现判死，须先用 TTF `name` 表对齐「标签/全名/族名」三套命名）；④ **走代理 `git push` 中途断流 ≠ 体积大**：实测待传仅 1196 对象 / 1.47MB 仍报 `unexpected disconnect while reading sideband packet`，加 `-c http.version=HTTP/1.1 -c http.postBuffer=524288000` 后一次成功（`lowSpeedLimit` 治「低速」不治「协议层断流」；先量对象数排除体积再换协议版本）；另补常见坑三条（README 明示的「提 PR 前完整验证序列」跑不全时必须逐项明示 NOT RUN，不许用「四门全绿」笼统概括；`audit:licenses` 这类门会**被缺失环境挡住**并给出脚本原话（属被阻塞、非失败），要按原话记录；两轴评审的结论是**假设** —— 本轮 Spec 轴的「scope creep」「无 FontFace 时下拉消失」两条经回代码核验**不成立/属既有行为**，采纳前必须核验判据（模式 27 同款））
  2.9.20 = 本轮（上游 #155 条目 4，desktop 独立等宽字体设置）四条实测 —— ① **用户可见文案是一种断言**：我把描述写成「terminal output 会跟随该设置」，而 xterm 的字体是 `TerminalPanel.tsx` 里的**构造字面量**（自绘 canvas，CSS 变量到不了）⇒ Standards 与 Spec **两轴各自独立**命中同一硬伤（HARD；判据 = 文案里每句「会/支持/覆盖」都要能指出产出它的那行代码，指不出就改文案或**显式声明边界**，不许留沉默缺口）；② **「可选」条目可以显式不做，但必须披露**：改 xterm 族名会改变字形步进 ⇒ 触发 refit ⇒ 向 PTY 重发 cols/rows（该文件正刻意冻结 `fontSize: 11`）⇒ 按最小改动原则不接线，改为在文案、实现注释、交付说明**三处**声明（评审据此把「未覆盖终端」判为已披露的可接受范围）；③ **评审新报也必须实测**：复审报「新注释与 tokens.css 矛盾（界面列表也进了 mono 栈）」，`grep` 实测 `--font-ui-preferred` 只出现在 `:root font-family` **一条**声明、两变量从不共存 ⇒ **证伪**（同类误报 2.9.16 已有先例）；④ **reasoning 模型的 `max_tokens` 是推理预算不是报告预算**：`router_query`/直连 Pro 给 1600 时 `reasoning_tokens=1600` ⇒ 输出只剩思考过程、**报告为空**（看着像「模型不会写报告」），给 8000 又撞 **MCP 60s 超时**（`Timed out after 60000ms`）；可用配置 = `router_provider_chat` 直连 + `deepseek-v4-flash` + `max_tokens 2500`（实测 ~9s 出完整报告，两轴分两次调用才谈得上独立）。另补常见坑五条（用户可见文案是断言；评审结论必须核验；reasoning 预算账；**测试接缝与写法敏感点** —— 别在别的文件重新发明已有契约测试落点、vitest 下 `import.meta.url` 是 `http://` 故 `readFileSync(new URL(...))` 抛 `The URL must be of scheme file`（本仓库用 `resolve()` 相对 Vite root）、契约解析器要求 `--x: ;` 的**空格**不可省（正则要 `:` 与 `;` 之间 ≥1 字符，省略即等于「没声明」）、空自定义属性**要声明不要省略**（无 fallback 的 `var()` 让整条 `font-family` 在 computed-value 时失效）；**同一环境故障别重复发现** —— Node 25 残缺 `localStorage` 这条 2.9.16 已记，本轮却又花一轮 A/B 重新推出来）；⑤ **两套单测都看不见的接缝只有真引擎能测** —— 写侧（JS 设置 `--font-mono-preferred`）与读侧（CSS 里**没有逗号**的 `var(--font-mono-preferred) "SFMono-Regular", …`）之间的合法性完全取决于写侧是否补**尾逗号**：`JetBrains Mono,` 是两个族名、`JetBrains Mono` 会被解析成**一个**假族名。单测断言的是「值」（`toBe("Cascadia Code,")`）、契约测试断言的是「CSS 文本里有 `var(...)`」，**两者都绿也不覆盖「拼起来是否合法」**。真引擎三态实测（Edge 153.0.4234.32 = Tauri 在 Windows 用的 WebView2 同源引擎；把**构建产物** CSS 内联进探针页读 `getComputedStyle().fontFamily`）：无偏好 = 内置栈不变；`Cascadia Code,` = 偏好在前且栈完整；**反例（去掉尾逗号）= 整条 `font-family` 被丢弃、等宽文本回落到界面字体**（无报错、只是字体错））。
  2.9.21 = 本轮（Chrome DevTools MCP 接入 + 已配置的 Playwright MCP 复活）三条实测 —— ① **「假死」可能死在观察者身上**：`verify_flags.py` 两次 `rc=124`，形态像「目标 flag 非法」，真因是脚本只在 `p.kill()` **之后**才读 stderr ⇒ 握手期间子进程写满 stderr 管道缓冲**阻塞**、父进程干等 stdout ⇒ 死锁；bisect 5 组（含**无 flag 对照组**）实测 `init=OK tools=29` **全部通过** ⇒ flag 一直合法。判据 = 卡住时先跑**对照组**把「环境问题」与「我的脚本」分开，且凡 `Popen` 长跑**必须起线程排空 stderr**（写满即阻塞，现场无任何错误信息）；② **canonical 是「声明的真相」≠「被读的真相」**：`sync_mcp_config.py` 只写 `settings.json` + `.mcp.json`，而本 CLI 实例**根本不读**它们 —— 会话里真实可见的 MCP 前缀集合与 **`.deepcode/settings.json`**（10 条）对上、canonical 那 18 条一条未加载（且 canonical 本身 UNTRACKED）。判据 = 拿**会话里真实可见的 MCP 工具前缀集合**去和各候选文件做集合比对，别读文档、别看时间戳；③ **「没浏览器」要先证伪**：报 `Chromium distribution 'chrome' is not found` 但 Edge 在场 ⇒ 必须实测 Edge 能否顶替（playwright 与 CDM 都只认 Chrome / Chrome for Testing ⇒ 不能），否则会把「路径不对」误判成「没浏览器」或反之。另：写 MCP 条目要用**本机已验证可用**的形式 —— 这台机器跑通的都是 `%APPDATA%\npm\*.cmd` 绝对 shim，裸 `npx` 只是文档里的形式。④ **改共享文件先量行尾**：本轮沉淀动作自己踩了这坑 —— 改写 `SKILL.md` 时先归一化成 LF 再写回，把整文件 1842 行的行尾从 CRLF 换成 LF（`reference.md` 因保留探测到的分隔符而幸免，同一脚本两种命运）。`newline=""` **不自动保行尾**，它只是「不做换行翻译」，决定落盘行尾的是**写进去的字符串**；而这类改动**不会让任何测试变红**、`safe_load` 照样成功，判据只能是**改前改后的行尾计数对比**（CRLF=1843=1842+新增 1 行、裸 LF=0 才算恢复）。
  2.9.22 = 本轮（Spec Kit 调研顺带修复的两处 skill frontmatter）—— **同一份文件、两个解析器、相反结论**：`.deepcode/skills/to-spec` 与 `to-tickets` 的 `description` 是含 `: ` 的**未加引号裸标量** ⇒ 严格 YAML 报 `mapping values are not allowed here`，而宿主 `readSkillInfo` 的 `catch { return fallbackSkill }` 把它静默置空（技能名由目录名兜住、**零报错**）。**我中途用另一个解析器的绿灯撤销过这个正确结论**：小脑 `cerebellum_skill_recall`（容错解析器）142/142 索引里这两个描述**一字不缺**，我据此判「流水线没坏」。**这个撤销是错的** —— 判据不是「文件坏没坏」，而是「**谁的判定有后果**」；决定性证据是**宿主自己渲染给模型的 skill 目录**（`implement`/`tdd` 描述完整、`to-spec`/`to-tickets` 为空），与 catch 预测**逐字吻合**。判据升级三条：① 「用 A 工具的绿灯否证 B 工具的红灯」之前，先确认两者**看的是不是同一个输入**、以及**谁的判定有后果**；② 判断「某文件是否损坏」前先问「**有几个解析器在读它**」；③ 修 YAML 裸标量就**加引号**，`safe_load` 通过**不等于**值完整（2.9.18 同源）。修复本身按字节做（`split(b'\r\n')` + 回写）以保住 CRLF（79/109），各 +2B，备份 `.tmp/spec_fix_backup/`，全仓严格扫描 138/2 → **140/0**。**闭环判据（本轮自加，比第一次修正更强）**：修复成没成立，要用**那条有后果的路径自己的解析器**做**正负对照** —— 取宿主 bundle 同款 `gray-matter`（`deepcode-cli-source/node_modules`）实测：修复前备份 **2/2 抛** `incomplete explicit mapping pair…`、修复后 **4/4 OK** 且 descLen **252/343/130/222** 与小脑 `skill_index` **逐一对上**（正负对照 + 跨源一致；`safe_load` 通过从来不是判据）。**同轮更正我自己刚犯的同款错**：我见两个 skill 目录里是**小写 `skill.md`**又不在宿主目录里，就推断「大小写 ⇒ 静默不加载」—— 读 `session.ts:1010` 后**被否证**（`path.join(root,name,"SKILL.md")` + `fs.existsSync`，Windows 大小写不敏感照样命中；且只有 `enabledSkills[name] === false` 才禁用、**缺键 = 启用**）⇒ **宿主 skill 目录是按轮次增补的相关度子集（本轮只列 17 / 磁盘 140），拿它当「清单」就是又一种「用错的判据」**。该现象**至今未定论**，不许写进结论 —— 这已是同一轮里第二次「判据选错」，也是本版最该记住的一条。
  2.9.23 = 本轮（DEEPCODE 用量归因 + cli.js 技能目录堆积修复）—— **模式 36**：`meta.isSummary`（09-19 已修）与 `meta.skillCatalog`（本轮修）是两个**互不相交**的累积种群，后者由 `appendSkillCatalogMessage` 追加 + `mergeSkillCatalog` **纯并集**产生、且被 `compactSession` 的 `if (...skillCatalog) continue;` **显式保护** ⇒ 实测会话 `eb37176b` 21 条存活、201,543 字符 ≈ **每次请求 50–57k token**（该会话 104,725 平均上下文的约一半；6042 次请求 ⇒ 6.44 亿里约 3–3.5 亿是重复目录）；修法 = 压缩时只保留最新一条（无损：`listPreloadedSkillCatalog()` 对全部消息取并集且**不看 `compacted`**，最新那条已含此前并集）+ 端到端夹具验证（压 `autoCompactWindow` 到 20000 **强制走压缩路径**，断言塌缩成 1 条且保留最新；夹具必坑 = 目录须是**真数组**，布尔占位 CLI 不认、补丁看似没生效）+ 两条补丁自身坑（**锚点若是自身替换文本的前缀 ⇒ 重跑二次插入**，`patch-compact-20260919.cjs` 至今有此缺陷；**存量修复必须跳过被进程持有的会话**，判据 = `Win32_Process` 里有没有 `--resume <id>`）+ 一条归因教训（**「消耗巨大」先归一**：总量只反映 时长×速率，6.44 亿被当成「今天烧的」实为 **73.2 小时**长会话累计，按 `req/h`/`ctx/req` 归一后只比历史中位数高 ~10%；且共用同一 key 的 CLI 与 DSH 在账单页**合并计数**，归因前先分账 —— DSH 侧按 `session.v*.jsonl.zstd` 解压 `data.usage.totalTokens` 按天汇总，注意 **v3/v4 同会话互为副本必须去重**，否则翻倍）。
  2.9.24 = 本轮（让钩子/调度器在 git clone 后存活 + 分离式钩子可观测 + GBK 崩溃）—— **模式 37**（能力「在磁盘上」却「不在仓库里」：4 个接线文件活在 gitignore 覆盖的目录里、命令还是绝对路径 ⇒ 新克隆静默无钩子；修法 = 相对路径（判据 = 引擎 `engine.py:131 discover(workspace,…)`、`create_subprocess_exec(cwd=cwd)` 以 workspace 为 cwd）+ `.gitignore` 逐级放行 + `git add` 不加 `-f`；三个事实：**跟踪态才是存活机制**、`check-ignore` 命中 `!` = 没被忽略、根 `.gitignore` 自身未跟踪 ⇒ 规则不随 clone 走）+ 常见坑 4 条（**配置字段 ≠ 生效开关**：`DEEPCODE_AGENTS__DEFAULTS__CONTEXT_WINDOW_TOKENS` 可被解析但 runner 读的是 `DEEPCODE_CONTEXT_WINDOW`；**分离式钩子必须自证**：日志首行带 `db=`、子进程 stderr 追加、非零退出留痕、>1MB 轮转；**计数只用当场测量**：`semantic_entries` 1863→1831 是 dreaming 巩固、不是丢记忆；**探针用错解释器 ⇒ 误得「门禁不存在」**：PATH 的 `python3` 是 WindowsApps 3.14（无 `pre_commit`），而 `.git/hooks/pre-commit` 钉着 `.venv` 的 `INSTALL_PYTHON` ⇒ 门其实跑了 10 道全绿）+ reference.md 追加 2026-09-27 案例行；提交 `b350643c`（`hooks.json` + 2 个钩子 + `scheduler.py` + 两处门禁豁免 = 6 files / +740−1）。
  2.9.25 = 本轮（TUI /MODEL 选模型即整进程崩 `EPERM: operation not permitted, open "C:\deepcode\.deepcode\settings.json"`）—— **模式 40**：`restrictWindowsAcl()` **先 `/inheritance:r` 再 `/grant:r`**，且目录授权缺 `(OI)(CI)`；而 `writeSettingsFile()` 是「先加固目录（`ensurePrivateDirectory`）再写文件（`writePrivateFile`）」⇒ 对目录的剥离**紧挨着**对文件的写入。实测 **`icacls <目录> /inheritance:r`（不带 `/t`）会传播到子项**，子项若只持有**继承** ACE（父目录有可继承 ACE 时新建文件实测只有 6 个 `(ID)` 项、无 token 默认 DACL 兜底）就被剥成 **0 个 ACE**（`D:AI`，属主也打不开；libuv 在 Windows 把 ACL 拒绝映射成 `EPERM`，POSIX 才是 `EACCES`）⇒ 同一调用里紧接着的写立即抛 EPERM；`.deepcode` 下累计 **17 个** 0-ACE 落点、跨 09-03→09-27 = **复发形态**。修复三层：① 现场逐个 `/grant:r "<DOMAIN\user>:F"` 恢复 + 被加固坏的目录补**可继承** `(OI)(CI)` 授权 + 其余 `/reset`（全树空 DACL 归零）；② **生效产物**打补丁 `.deepcode/cli/.acl-wedge/patch-private-storage-acl.cjs`（**先授后剥**，授权失败即保留继承 ACE；目录改 `(OI)(CI)`，带自愈传播）+ 幂等守卫 / 唯一命中断言 / `node --check` / 备份 `cli.js.bak-20260927-173552-aclwedge-global`；③ 复现与回归 harness `.deepcode/cli/.acl-wedge/repro-empty-dacl.cjs` —— **抽出 bundle 里的真函数**跑生产顺序：改前 `settings ACEs=0` + `REPRODUCED: EPERM open`，改后 `ACEs=1` + `exit 0`（A/B 同一 harness，负对照 = 未打补丁的 .bak）。两条教训：**Windows 的 `EPERM: operation not permitted, open` 先数 ACE**，别先怀疑锁/只读；**同一语义的两份实现会各自漂移** —— 仓内 `core/private_storage.py` 早已是先授后剥 + `(OI)(CI)`、docstring 原文就写着 strip-first「could leave a path with no usable ACE」，JS 侧却仍是旧写法。待办：上游 TS 源（`deepcode-cli-source` 分支 `pr/private-storage-and-key-hash`）未同步 ⇒ 重建 bundle 即复发。
  2.9.26 = 本轮（按用户指令 `@vegamo/deepcode-cli` 0.4.0 → 0.4.3 升级 + 按本 skill 重打补丁）—— ① **`npm i -g` 会清空包目录里所有不在 tarball 内的文件**：我把升级前备份 `cli.js.bak-20261007-pre-043-patched` 按旧惯例放进包目录，同一条升级命令把它连同 09-14~09-27 的 10 个历史 `.bak` 一并抹掉（升级后目录只剩 tarball 内容、mtime 全变 10:16）⇒ **备份必须放包目录之外**（本机安全落点 = `C:\deepcode\.deepcode\cli\`）；丢失内容可由「vanilla 0.4.0 + patch 脚本」重建、属可逆损失，但模式 7/10 的「改前留 .bak」此前**没写落点**，本轮补齐（见常见坑新增条）。② **五个本地补丁在 0.4.3 上三种命运，判据 = 先在 vanilla 里查补丁要保护的函数/形态还在不在**（不许无脑全跑）：patch-v040 / patch-compact（先查 `priorSummaryMessages`=0 才跑，防不幂等双插）/ patch-skillcatalog **照打**，五个锚点 1:1 全中、`node --check` 0；**bash-wedge 已上游化** —— vanilla 0.4.3 自带 `isUsableCwd`/`getSessionCwd` 脏 cwd 即删（与本地补丁逐行同义）+ drain deadline + `HELD_PIPE_NOTE`，⇒ 其锚点是「未修形态」，重跑必然 `found 0 (expected 1) -> abort`，**abort 是预期而非故障，别改锚点去迁就**；**acl-wedge 目标已消失** —— 上游整体删除 private-storage ACL 模块（`restrictWindowsAcl`/`icacls`/`writePrivateFile`/`ensurePrivateDirectory` 全 0 命中）⇒ strip-first 的 EPERM 向量随之不存在，跳过 + 记录，别硬套模式 40。③ 验证按 `.mr/README.md` 强制清单：`test_compaction_patch.py` PASS（40 摘要 → 1）、`test_skillcatalog_patch.py` PASS（25 → 1，79,230 → 8,598 字符）、`deepcode --version` = 0.4.3、`deepcode -x -p` 冒烟 rc=0 回「OK」、marker `/SF-MODEL`=2 `/SC-MODEL`=2、`settings.json` ACE=1 且 `.deepcode` 全树 0-ACE=0（上游不再碰 ACL ⇒ 历史 0-ACE 形态失去新增来源）。待办：`/MODEL` 两级菜单仍需人工在 TUI 点验；升级时无 node deepcode 会话持有 cli.js ⇒ 无宿主需重启（DSH subagent-deepcode 走 `cli/exec_cli.py` python 链路，不吃 npm cli.js）。
  2.9.27 = 本轮（用户报「`/MODEL` 下拉里的**小米模型**升级后不见了」）—— **模式 7/10 的变体：改了生效产物却没回流到重打清单**。小米子菜单是 09-27 **手工改进 0.4.0 bundle** 的，**从未写进任何补丁脚本**（`.mr/*.cjs` + `new_dd_*.txt` 模板里 grep `XM`/`mimo`/`xiaomi` **全 0 命中**）⇒ 今日 0.4.3 升级（`npm i -g` 清空包目录）+ 重打清单只覆盖 SF/SC ⇒ marker 实测 `XM_*`=0 而 `SF/SC_MODEL_ENTRY`=3，**单点静默丢失**；**后端链路全部完好**（`router_mcp_server.py` 的 xiaomi provider/分层策略、`settings.json` 的 `xiaomi` 块、`.env` 密钥都在，只是菜单没有入口）。修法 = 把 XM **并进 v040 模板（10 处）**（`new_dd_constants_extra.txt` 加 `XM_MODEL_ENTRY` + 4 个 `provider: "xiaomi"` chat 模型；`new_dd_body.txt` 加 currentIndex 数组 / optionCount×2 / 三态派发 / xm 分支 / leftArrow / items 行 / render 分支 / title）⇒ **未来升级重打即自动恢复，单源、不再新增一次性脚本**。重建与验证：`npm pack @vegamo/deepcode-cli@0.4.3` 取 vanilla → 跑 v040+compact+skillcatalog → **diff 现网 vs 重建 = 9 hunk 且只含小米**（证明无未知手改 ⇒ 可整体替换）→ 替换 + `node --check` + marker（`/XM-MODEL`=1，与既有 `/SF-MODEL`=1 **同口径**）；**新增回归 `scripts/test_xiaomi_menu_patch.cjs`：不数 marker，而是抽出 bundle 里发货的表达式 `vm.runInNewContext` 求值**（optionCount(model)=7 / 派发 index 6→"xm" / xm 子菜单 4 项 / provider=xiaomi / ASR-TTS **负断言** / 模板漂移守卫），31 项全绿；端到端**正负对照** —— 夹具项目 `provider.active=xiaomi` + 真 key 回 `XM_E2E_OK`（rc=0）、换假 key 得 `HTTP 401 invalid_key`（= 真打到小米端点、**未静默回落 DeepSeek**）；`test_compaction_patch.py`（40→1）/ `test_skillcatalog_patch.py`（25→1）重跑 PASS。三条教训：① **「我改过生效产物」≠「它能扛过升级」** —— 判据是「重打清单里 grep 得到该符号吗」；② **整体替换产物前必做「重建等价性」diff**（vanilla+全补丁 vs 现网，差异必须**只含本次新增**），多出 hunk 说明有未知手改、整体替换会一并抹掉；③ **marker 计数不是接线验证**（符号在 ≠ 分支接上）⇒ 菜单/派发类改动必须抽出**发货表达式**求值断言 + 一条负断言。另记本仓库 bash 工具坑：`python3 - <<'PY'` heredoc 会被包装层吞掉（本会话两次 ⇒ 一律 `python3 -c` 或先落文件）。
  2.9.28 = 本轮（bounty-mcp 侦察管道两 bug 修复，LaunchDarkly 轮实测暴露）—— ① **间歇性出口故障 = rc=0 静默假阴性**：httpx stage 在 DNS/连接全快速失败时 rc=0 + 0 输出 + status=ok，与「目标真没响应」不可区分（run32/35 复现）；两个直觉假设（PATH shadowing / 大写 .EXE 路径）被**同进程三方对照 + 6 轮交替实验**否证 —— 成功/失败**跟时间走不跟代码路径走**（失败 16-18s 全快速失败、成功 21s+），修复 = count==0 时 `_summarize` 附 `warning` + httpx `-retries 2`；② **默认值与硬顶绑死同一常量**：`timeout_s=max(30, min(timeout_s, STAGE_TIMEOUT))` 把调用方 2400 静默钳回默认 600 ⇒ docstring 声称可调、实际不可调；修复 = 独立 `STAGE_TIMEOUT_CAP`（env 可调，默认 7200），验证 = meta 断言（2400→2400 / 10→30）+ 生命周期跑完；③ 验证环境用 `BOUNTY_ROOT` env 隔离（临时 ROOT + .example 保留 TLD 假域名端到端）不污染真实台账；教训：**「0 结果 + 成功退出」先分真阴性/假阴性**（复跑对照 + 耗时签名），**读代码得出的假设仍需对照实验否证**（本轮两个假设全错），**MCP server 修复需重启宿主生效**（模式 22，本会话宿主待重启）。
  2.9.29 = 本轮（用户报「C:\deepcode\tools\ghidra_12.1.2_PUBLIC 下的 ghidra_mcp_bridge-5.17.0-py3-none-any 是不是有问题给我修下」）—— **产物自洽 ≠ 产物现行**：该 wheel zip CRC 全过、RECORD 19/19 哈希全对、dist/ 与 Ghidra 根双副本 sha256 一致，却是 07-24 14:52 的旧构建 —— 此后 `python/bridge_mcp_ghidra/` 新增 23 个模块（`dc_*`×11、`v8asm*`×5、`ida_bridge*`×2、`bun_*`×4、`js_bundle_analyzer.py`）且 `config.py`/`static_tools.py` 07-27 已改，**从未重建**；打包配置 `packages = ["python/bridge_mcp_ghidra"]` 本是整包打入 ⇒ 按 setup 脚本明示的 `uv tool install <wheel>` 装它就得到缺 23 模块的残缺桥；现役 MCP 走 `uv --directory ... run bridge-mcp-ghidra` 源码执行 ⇒ **线上无症状、雷在部署路径上**（无症状故障）。wheel 躺在 Ghidra 根目录是 `ghidra-mcp-setup.ps1:1049`（copy it to the Ghidra root）的**设计落点**，不是垃圾。修 = `uv build --wheel` 重建（14→37 模块）+ 回填双落点 + 终验三绿（RECORD 42/42、wheel↔源码 37/37 逐文件 sha256、zip test）。三条判据升级：① 产物只做 CRC/RECORD/哈希自检只证**自洽**，证不了**时效** —— 必须与源树逐文件 sha256 对账（12 同/2 漂/23 缺一测便知）；② 产物落在怪位置先 grep 谁生成/谁引用它再动手；③ 哈希孪生一起过期 ⇒ 双落点必须同换。附带：`.venv` 链向不存在的解释器被 uv run 自愈重建（潜伏故障点）；待办 = live 桥 `Tool already exists: analyze_js_bundle` 重复注册告警（未修）、Ghidra GUI `hs_err_pid38172.log`（awt.dll JVM 崩溃）与 wheel 无关未动。已正式提炼为**模式 41**（已知修复模式）+ description 触发词。
  2.9.30 = 本轮（前缀缓存稳定性审计 → 易变件后置修复，B/C/D 线决策的 D 线落地）—— **模式 42**：deepcode-cli 会话 `185a65a8` 实测（`prefix_churn.py` 的 segment/observe/CacheRateCard 三件套）：全请求 ≈54K tokens、头部 4 段 ≈6.3K，基线纯追加 churned=0（架构健康面为真），但**易变块坐在前缀第 2 位**（日期+模型名+pwd+env json，`getRuntimeContext` 产物）——突变仿真 sys1 翻转 **churned 49,799**、技能目录更新 **churned 48,656**，单请求成本当量 112K vs 无缓存 54K（库计价 write 1.25× ⇒ 2.08×）；而 `getRuntimeContext` 全库只渲染一次（sys1 冻结）⇒ 雷是**潜在**的（/model 切换、翻日期、任何重写即引爆）。修 = `OpenAIMessageConverter.buildMessages` 把易变块**搬到请求尾部**（`meta.runtimeContext` 标记 + 旧存档 `# Local Workspace Environment` marker 兜底、`isSummary`/`skillCatalog` 豁免防误伤）+ 3 条回归测试钉死不变量；**每请求新鲜渲染被实测否决**（env 渲染跑 5+ 子进程 = 100-300ms/次，会把省的钱变成纯延迟）。终验：402 测试 392 过 0 败；真实请求日志 `[system, user, system(易变块)]` 尾置实锤；落地按**校正后的**清单（产物是 `cli.js` + `chunks/` 分包、全局包根无 `dist/` 子目录，chunks 必须整目录替换防旧分包残留——AGENTS.md 清单已同步修正）。判据三条：① **位置即代价**：同样内容放头部 vs 尾部，变更成本差 ~250×（50K → 200 token）；② 优化项上墙前先量实现成本（重渲染的子进程探针）；③ 好架构的静默证据（基线 churned=0、sys0 无易变数据、catalog 同内容去重+尾部追加）也要写进结论，别只报雷。已提炼为**模式 42** + description 触发词。
  2.9.31 = 本轮（bsk 交还输入面板「按住 0.6 秒交还」修复，BrowserSkill-main EXT 0.3.2）—— **模式 43**：capture-suppress 守护的事件撤销队列**计数不平衡**（IDOR 过滤/状态移除错误吞噬/定义自定义元素回调里落进零态）+ 粘性 `suppressUntil`（本被构造为无限期）+ `checkPanel` 瞬态归并 20/200ms 窗口竞态丢事件 ⇒ 交还面板 **100% 不可见、零报错**（用户只见一枚角标）；且 `settle` 只认 keyup ⇒ 误击 <600ms 松开也立即交还；结果无人类延迟证据 ⇒ agent 分不清秒回与真人交还。修复 = 冷却期豁免 `bypass_*` 且扩展消息不归队列（计数恒归零）、label 标记面板不可压制 + `checkPanel` 优先级提升 + `suppressUntil` 钳 4s、hold-to-confirm（**keyup 时要求持有 ≥600ms 才结算**，中途松开只走半途进度 + 300ms 移出容忍）、证据标签 `[elapsed X.Xs]`。终验：val_1 弹窗渲染 / val_2 误击后面板仍在按钮复位 / val_3 按住 900ms 面板消失 + `outcome=continued note="[elapsed 154.9s]"`；usage 层把 `continued`+`[elapsed <3s]` 当可疑复核。附带实测坑四条（已入常见坑）：IME 全角标点毁 SendKeys 键串（「模式：」乱串）、逐条 bash 命令回显抢 SetForegroundWindow 焦点 ⇒ **宏链单 PowerShell 进程原子执行**、扩展启用位在 Secure Preferences（MAC 保护）不可手改（dev `--load-unpacked` + 换 browser-signature）、pnpm/rolldown 空 binding 目录**别删 node_modules**（把 npm tarball 解进空目录）。详见 reference.md 台账 2026-10-11 bsk handoff 行。
  2.9.32 = 本轮（2026-10-12，模式 43 收尾：交还按钮可发现性补丁，EXT 0.3.2 文案）—— hold-to-confirm 门上线当天被真实用户当故障**绕过**：单击「完成并交还控制权」被门正常拒绝（<600ms=误击），但按钮文案不含「按住」、提示只在 hover tooltip ⇒ 用户报「点击交还无效」并按「取消」结束交还（F-17 报告实际已由人工提交，无损失，仅交接仪式没走完）。修 = 10 语言文案**双落点**同换（源 `packages/i18n/src/locales/*/extension.json` + 现役 `dist/chrome-mv3` 的 content.js/background.js/chunks/src-*.js）改「按住 0.6 秒交还…」，逐语种对账（新 10 语种 ×3 文件、旧 0）+ `node --check` + `jq` 全绿；纪律 = 凡 request-help 的 prompt 必写「按住约 0.6 秒再松开」。新增判据见模式 43 补记与常见坑新条（防误击门必须自解释操作方式）。
  2.9.33 = 本轮（2026-10-13，deepcode-decompiler MCP 唤醒 + claude.exe 挖掘续）—— 三重静默失效：① uv venv trampoline（Scripts/python.exe 45KB）把 base 解释器旧路径 C:\Users\raymo\... 烤进 exe 本体，用户目录改名 C:\Users\Raymond Ginger 后 spawn 即 「entity not found (os error 2)」，只修 pyvenv.cfg home 无效（两处都要修）；② server 以 -I 启动吞掉全部 PYTHON* env（PYTHONIOENCODING 声明无效）⇒ Windows cp936 stdio 上 json.dumps(ensure_ascii=False) 写 initialize 响应即 GBK 崩（连「报修」本身都不可见）；③ MCP 注册只落 mcp_servers_canonical.json 而宿主读 .deepcode/settings.json（模式 22 复发） ⇒ 工具永不出现。修 = 真 python.exe/pythonw.exe + python3.dll/python313.dll 顶替 trampoline（旧件备份 *.trampoline.bak，import angr 9.3.3/unicorn 2.1.4 全通）+ mcp_decompiler_server.py 顶部对 stdin/stdout/stderr reconfigure(encoding=utf-8, errors=replace, newline=\n)（MCP stdio 协议本就是 UTF-8，必须钉在代码里）+ 注册双落点（canonical + .deepcode/settings.json，含 ghidra-mcp 条目，宿主重启后生效）。冒烟 = stdio JSON-RPC initialize + tools/list 16 tools 全绿。 同轮 claude.exe（Bun 单文件 245MB）挖掘续：复原 .bun 段布局（rec_table 48B 记录 + trailer 「\n---- Bun! ----\n」+ offsets 尾表）、抽出 17MB @bun @bytecode @bun-cjs 主 bundle + image-processor/audio-capture 两个内嵌 .node（MZ PE）、functions map（17,999 minified 声明 + 102 实名）+ 统一审计报告（权限面/出站面/环境变量面/沙箱面）。教训四条：uv trampoline 烤死 绝对路径 ⇒ 改用户名后 pyvenv.cfg 与 trampoline 双双修复；-I 隔离模式吞 PYTHON* env ⇒ MCP stdio server 必须代码内钉 UTF-8；sed/python -c 反斜杠串经 JSON→bash 两层转义被吞且 rc=0 静默 no-op ⇒ 一律落脚本文件做字节级替换；纯魔数扫描在超大内嵌载荷上必假阳（Bun 单文件被判 go，pclntab 魔数撞车）⇒ 魔数检测须限定节边界 + 结构校验。
  2.9.34 = 本轮（用户报「昨晚 deepcode --resume 7d607490 陷入死循环，请修复」）—— **模式 44（模型退化 noop 循环：文本说停、tool_calls 照发）**：mimo-v2.6-pro 会话在 P1a 收尾任务里陷入「assistant 文本=『停止空转，现在用 Read 工具』+ 实际 tool_calls=两条 `bash echo *`（description=noop、sideEffects=[]）」的退化循环，12 分钟 242 条（echo x×88 / echo y×87）；两次自动压缩 + 三次用户质问（「又循环了是吧」「发生什么故障了」「继续，但是不要再循环了」）均不自愈，`reasoning_content` 里模型自述 "I've been stuck in an infinite loop" 而发出的 tool_calls 照旧 ⇒ **计划文本与工具调用脱钩是生成层退化，不是理解层**；历史 echo 模式 + 摘要「下一步用 Read」句式自我喂养 ⇒ resume 重放必然续命；harness 无 noop-loop 断路器（「说 A 发 B」零门拦）。修 = `scripts/repair_noop_loop_sessions.py`（确定性手术：全 tool_calls 均为 echo+noop 的 assistant 轮**连同其 echo 结果**打 `compacted=true`，请求构造 `filter(!m.compacted)` 即不再重放；幂等 + 备份 + 临时文件回读校验后原子替换 + **holder 检查拒绝编辑活会话**）：385 条中 294 条退化 → live=8（4 系统 + P1a 真摘要 + 3 用户消息），悬空 tool_call=0；行为验证 = **cd 到会话自己的 workspace** 后 `deepcode -x --resume <id> -p "Reply with exactly OK"`，46s 干净回「OK」、新增 2 条零 tool_calls（从别的 cwd 跑会报 `No saved session found` —— resume 按 cwd 映射的 project 目录查，**不是会话丢了**）。判据三条：① 「停止循环」的文字不是停止循环的证据，判循环只能看 **tool_calls 序列**；② **用户「继续」是毒循环的续命燃料**（每条都把退化模式重新喂进上下文）⇒ 先 Ctrl-C 再跑脚本，别在循环会话里继续对话；③ holder 探针会把观察者自己算进去（DSH runner 的 node.exe 携带整条 pwsh 命令文本、含我写下的 session id 字面量，两次误报 holder 且查询时进程已退）—— 把字面量藏进 .ps1 再探实测真 holder=0，进程探针一律排除自身调用链。已知缺口（未落地）：harness 侧 noop-loop 断路器（候选：请求构造前检测连续 noop 轮 → 注入系统告诫 / 中止会话），属上游向改动，落地前靠本脚本兜底。
  2.9.35 = 本轮（P 系列安全收口，2026-10-14）——① `scan_secrets.py --path` 扫仓库外路径即崩（`Path.relative_to(ROOT)` 对界外输入抛 ValueError 而非容错），修 = 相对化 try/except 容错 + `--path` 回归；同轮给规则做高置信分级 + `--fail-on` + canonical URL-凭据规则，验收 `test_the_repo_canonical_file_has_no_inline_credentials`（tests/test_scan_secrets.py:91）；② `safe_http.is_public_ip` 被 IPv6 隧道形绕过（只解包 `ipv4_mapped`：NAT64 `64:ff9b::/96` RFC 6052、local-use `64:ff9b:1::/48` RFC 8215、IPv4-compatible `::/96` RFC 4291 的内嵌 IPv4 不判内网 ⇒ CVE-2026-85740 类 SSRF 绕过类），修 = 三类隧道前缀取内嵌 IPv4 再判 + 32 行回归（36/36 绿）；③ 权限三模式扩六模式（default/plan/accept_edits/auto/full_auto/bypass），bypass 于 `_apply_approval_policy` 单点 ask→allow、deny 永不降级、敏感路径黑名单保留（ADR-0001 + CONTEXT.md 术语表）；④ P2b/P2c 核查收口：`tools/harmony-next/` 整目录在 `.git/info/exclude:45`（仓外个人层，无需动作）、`tools/*mcp*.py` 四文件扫描零命中。教训四条：SSRF IP 分类必须覆盖 IPv6 隧道形（映射形修了隧道形没修 = 修一类漏一族，每种前缀各立一条回归）；`relative_to()` 对界外输入抛异常不返回 None，`--path`/`--dir` 类入口先想「输入在仓库外」；动仓外资产前先 `git check-ignore`/`.git/info/exclude` 定界（刻意排除 ≠ 卫生问题）；并行工作流的红先定性再收口（49 hooks/external 失败集合与 HEAD worktree 逐条一致、app_server 4 红在 HEAD 全数存在且更多、loop_cli 挂死 HEAD 复现、symlink 5 红 WinError 1314 环境），不捆绑提交。本 skill 为 canonical 单副本（.dsh/~/.dsh/.claude 三镜像均未部署 deepcode-repair），无镜像同步、无宿主需重启。
  2.9.36 = 本轮（run-lease holder 便条跨平台修复，2026-10-16）—— **模式 45**：Windows `LockFileEx` 是**强制区域锁**，run 租约持有期间锁文件经任何句柄（含同进程）读写均以锁冲突失败 ⇒ 原写在锁文件内部的 holder 便条**从没落盘**（写被拒、`except OSError: pass` 静默吞掉），`run_holder()` 恒空 ⇒ 同进程排队回合报 "session is being run by another process"；POSIX `flock` 是**建议锁** ⇒ Linux CI 全绿、4 个 turn-queue/steering 测试只在 Windows 红（平台差分盲区）。修（`3b31a5b9`，`core/sessions/store.py` +38/−12）= 便条移**无锁 sidecar** `.running/<id>.holder`（`_run_holder_note()`），`run_holder()` 先读 sidecar 再回退锁文件正文（兼容修复前写在锁内的旧 holder），回归 `tests/test_session_run_lease.py` +16；沉淀 = 模式 45 + 常见坑「锁文件状态便条」条 + reference.md 台账行；canonical 单副本、无镜像同步、无宿主需重启。
  2.9.37 = 本轮（CI harness 跑测全程 Windows Terminal 弹窗，2026-10-18）—— **模式 46**：`cli/service_cli.py` `_start_detached` 与 `tests/app_server/test_service.py` 的 detached spawn 用 `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP` ⇒ 服务进程**完全没有 console**，其任何 console 子进程（venv `python.exe` 启动器拉真实解释器、automation spawn exec_cli、redirector 测试拉服务）拿不到可继承 console ⇒ Windows 分配**新可见 console** ⇒ Win11 默认终端（WT）每 spawn 一弹，harness tests 腿一轮实测 **59 次**；机制用受控 A/B 钉死（detach 父=1 弹 / CREATE_NO_WINDOW 父=0 弹）。修 = 两处 flag 改 `CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP`（**替换不可叠加**，MSDN：DETACHED_PROCESS 在场时 CREATE_NO_WINDOW 被忽略）；隐藏 console 被全部后代继承 ⇒ 永不弹窗，`CREATE_NEW_PROCESS_GROUP` 保留 ⇒ 服务仍独立 console（不收启动方 Ctrl+C、启动方退出不影响服务），detach 语义不变。提交 `46509aa2`。验证：同 5 测试弹窗 delta 3→0、全量 `test_service.py` 30 passed delta=0、harness tests 腿 22 分钟三 Python 全程 delta **0**；同轮 116 红经父提交同树 A/B（12/13 同红）定性为 74 提交合并既有红、与本修复无关。待办：desktop/audit 期 2 次 cmd.exe 闪现（ppid=11044）未定位；`.deepcode/hooks/cerebellum_{dispatch,failure_signal}.py` 同型 DETACHED_PROCESS（用途=脱离宿主管道，改动需另行定性）。
  2.9.38 = 本轮（DSH 启动器 `start-harness-safe.cmd` 双击开错 UI，2026-10-21）—— 3081「有 HTTP 响应」被当 DSH 存活证明，而 DeepCode `app_server.service --database … --port 3081`（PID 20936，显式 --port）同端口共存 ⇒ 打开的是 DeepCode web 客户端；同日挖出身份探针 fail-open 缺陷（身份正则 `apps[/\\]cli[/\\]…` 的 `[/\\]` 字符类穿不过 cmd→PowerShell 引号层，`-match` 抛错后 foreach 落到 `exit 0` ⇒ 正则坏 = 任何监听者都判 DSH 活）与 Desktop/仓库双副本一字漂移（`holder name : ` vs `holder name: `）。修 = 三态**身份**探针（0=DSH cmdline `-like '*apps*cli*lib*bin.js*'`/`'*apps*cli*src*bin.ts*'` / 3=核实空闲 / 2=外来占用或查不清），`-like` 通配去正则 + `try/catch { exit 2 }` fail-closed（错误一律 2 绝不 0），批处理非 0 非 3 一律 :occupied（打印 holder pid/name/cmd + 拒开浏览器 + exit 1）；退出码弃 1 改 3（1 与 PowerShell 通用失败码撞车，失败不会被误当"空闲"去开双实例）；双副本写一复制一、md5 `e0eaa7dc…` 对账一致，snap-* 日期归档刻意不动。验证 = cmd.exe 实测 7 项全绿（探针行由 grep -aF 从成品文件逐字节取、不经 bash 转义层：T_LIVE=2+holder 打印 / T_FREE=3 / T_DSH_FWD=0 / T_DSH_BWD=0 / T_FOREIGN=2 / T_BROKEN=2 = fail-closed 实证 / 测后清场 0 监听）。教训：端口探活探**身份**非**连通**；判定器失败方向必须「拒绝」且真喂坏输入验证方向；验证走生产同款交付路径（bash/JSON 转义层测试可与生产结论相反）；多副本收尾 hash 对账、CRLF 判据用 `file`/`od`（`grep -c $'\r'` 假阴性）；「已迁走/不再共用端口」类时效断言被活体证伪要改回「随时可能回来」。沉淀 = dsh-harness-repair 1.20.0（历史修复记录）+ reference.md 台账行；canonical 单副本（三镜像均未部署 deepcode-repair，无镜像同步）、无宿主需重启。
  2.9.39 = 本轮（同日续：迁端口共存 + service start 30s 收尸 bug）—— 1.20.0 加固的 DSH 启动器 `:occupied` 首次实战即拒绝对的占用（app_server PID 20936），用户裁定迁端口：`service_state.py DEFAULT_PORT 3081→3090`（3081 永久划归 DSH）。迁后 `service start` 反复"did not become ready"——**根因不是挂死是慢**：`harden_private_tree(force=True)` 冷启动全量重跑 sessions 树（181 文件 × ≤3 次 icacls/文件 = 25-90s）撞硬编码 30s 等待 ⇒ `_stop_startup_child` **杀掉健康启动中的子进程**（销毁证据+误报失败）；faulthandler.dump_traceback_later 打栈证"栈在推进"（12s 处深栈于 private_storage/subprocess 通讯）。修 = `_START_READY_TIMEOUT=240.0` 五处 30 硬编码统一（start_service/restart_service/_start_detached/CLI handler；240 ≥ 观测最坏 90s×2 余量）。feishu_approver（用户未入库 WIP）依赖注入重构（RemoteController request/send）漏写 `_rpc_request`/`_send_message` 两收尾方法（`__init__` 即 AttributeError），按 `RequestFn/SendFn` 类型签名机械补齐——签名完全由 remote.py 类型锚定，不改重构方向（AskUserQuestion 用户批准）；重启验证 identity→200 + rpc→200。**教训**：① "did not become ready" 先分挂死 vs 慢（前台跑 EXIT=124 零输出=真挂 / faulthandler 栈在推进=慢）；② **超时常量是容量假设不是配置**——随数据线性增长的成本配固定 30s 超时，树一长大就注定误杀；③ 超时收尸销毁证据，诊断期先摘收尸；④ detached 启动空格路径必须内嵌引号（否则 argparse 秒退+DEVNULL 死因不可见）；⑤ 注入重构漏写收尾方法 = 活到 `__init__` 才崩，判据 = 方法名只有调用点无定义点；⑥ 动用户未入库 WIP 前必须 AskUserQuestion；⑦ 迁端口整链收口（服务默认值+下游订阅方+启动器端到端），只改常量=半迁移。验证 = py_compile 全过 + land_check 五门全绿 + 3090 ready（pid 11712）+ 3081 DSH UI 开窗 + feishu 34184 连 3090。沉淀 = 本台账行 + dsh-harness-repair 1.20.1；canonical 单副本、无宿主需重启。
  2.9.40 = 本轮（用户报「deepcode --resume e293fffe 的数学学习会话停了，报错请修复」，2026-10-22）—— **模式 47（会话落盘态中毒：一条缺 name 的 tool_call 把该会话每次请求都拒死）**：`e293fffe` 的 jsonl 里有一条 assistant `tool_calls[i].function.name=null`，已持久化 ⇒ 请求构造逐字回放 ⇒ provider 反序列化即拒 `400/422 missing field \`name\` at line 1 column 284562`（列号=请求体偏移），该会话**永不回话**、换模型无效，而**新会话 `-p "Reply with exactly OK"` 秒回 OK** —— 这条负对照 30 秒把「供应商故障」与「落盘态中毒」切开，是本轮最有价值的一步。修 = 字节级手术（先备份 `*.bak-…-badtoolcall` + 临时文件回读校验 + 原子替换 + **保 CRLF**，见 2.9.21④），判据用「tool_calls 与 `role=tool` 结果**逐条配平**」而非数行数，摘掉缺 `name` 的 tool_call（只摘坏调用、留好轮；`compacted=true` 那种整轮隐藏是模式 44 的做法，对本模式也有效但代价更大）；同批丢失的 `F:/MATH/01-analysis/05_级数理论.ipynb` 按 payload 重建（9336B / 11 cells 合法）。**验证三判据全绿**：① 修复后 error.log 该 sessionId **零新条目**；② `deepcode -x --resume <id> -p ...` 干净回 `OK` rc=0、新增 assistant `tool_calls=0`；③ 全量 `tool_calls=45 / results=45 / nameless=[]`。**分账教训**：修复后错误**类别**从 400/422 变成 `stream idle 60s`（小米 mimo 对该大会话 60s 不吐字）——**类别变了 = 第一类已修好**，第二类是独立的供应商/上下文规模问题，混进一本账会把「已修好」误判成「没修好」。沉淀 = 本台账行 + 模式 47 正文 + 常见坑条 + description 触发词；canonical 单副本、无宿主需重启。
  2.9.41 = 本轮（2026-10-22 续）—— **更正 2.9.40 里写错的修法**：模式 47 当时实际做的是「从该轮 tool_calls 摘掉缺 name 的条目（摘空则整键移除）+ 清掉 content 里的遗留 XML 工具调用残留」，**不是**打 compacted=true（那是模式 44 的整轮隐藏；对本模式也有效但代价更大，且会连带丢掉该轮 reasoning_content）。错因：2.9.40 写台账时照抄了模式 44 的机制描述，属「沉淀文字与实际手术不一致」—— 修文档也要像修代码一样拿真实产物对账（拿 bak 备份 diff 索引 89 就能一次看出 compacted 根本没变过）。**同批落地**：scripts/repair_nameless_toolcall_sessions.py（一条命令修同类中毒会话），编码 2026-10-22 实测手术：摘坏调用 / 清 XML 残留 / 保轮身，幂等 + 备份 + 临时文件回读校验 + 原子替换 + 保行尾 + holder 检查拒绝编辑活会话。**实测证据**（拿真实毒样本副本端到端）：dry-run 命中第 89 行 1 个坏调用；真实修复后 balance 42/42 配平、nameless=0、mp_keys 只剩 reasoning_content（tool_calls 整键移除）；重跑报 nothing to do（幂等）；对已修复的健康会话跑返回 nothing to do 且零写盘（阴性对照）。**教训**：沉淀里凡写「与模式 X 同机制」的句子，必须回读 X 的实际产物确认，否则就是把一个从未发生过的因果写进知识库。
  2.9.42 = 本轮（2026-10-22 续：用户报「我给DEEPCODE审批机器人发消息没有反应啊」）—— **模式 48（飞书长连接收不到消息事件：飞书服务端静默丢弃，缺后台事件订阅/权限）**：feishu_approver bridge 全链路「看起来都健康」——`ws ESTABLISHED`、keepalive pong 正常、消息经 API `GET /im/v1/messages?container_id_type=chat` 在服务端**确实存在**、发送者 open_id 在白名单里、代码 `_on_message` 注册无误——但 `im.message.receive_v1` 事件**一条都没推到**，零报错零警告。**决定性判别（双通道探针，一步定界）**：card.action.trigger（卡片回调）与 im.message.receive_v1（消息事件）是飞书长连接上**互相独立的两个订阅**——给用户发一张带按钮的诊断卡片，用户「点按钮 + 发文字」一次搞定：**按钮回调 3 次全到、文字事件 0 次** ⇒ 定界为「飞书侧没推消息事件」，代码无罪；若两者都到 ⇒ 才查 bridge 代码；两者都不到 ⇒ 先查连接被抢/整体订阅。修 = 用户在开放平台后台「事件与回调」补加 `im.message.receive_v1` 订阅 + 权限 `im:message.p2p_msg:readonly` + **「版本管理与发布」创建版本并发布**（改配置不发版不生效，最容易漏的一步）；改完再发一条 `Test` 即推到（18:14:53 实证）。**诊断纪律**：① 探针必须**抢到唯一消费位**才可判「飞书没推」（飞书同一 app 多条长连接只投递其一，残留旧实例会偷事件——杀探针/bridge 一律 PowerShell `Get-CimInstance | Stop-Process`，git-bash 会把 `/PID` 转义坏）；② DEBUG 探针要自带 FileHandler + faulthandler + 自动重启循环（首版探针 12m 无痕 exit 1 差点断链，探针自己死了会伪装成「飞书没推」）；③ 应用配置 API 全部 99991672 scope 拒绝 ⇒ 后台配置只能人改，别在 API 上耗时间；④ venv `python.exe` 是 shim+真实解释器**两 PID 一对**=一个实例，别误判成多实例。终验：重启正式 bridge 为唯一消费者，用户发 `状态` ⇒ 日志 `message from=ou_7b7f... text=状态` + `command=status` + 2 秒后 bot 回「工作区：C:\deepcode…」，收→处理→回三段全通。沉淀 = 本台账行 + 模式 48 正文 + 常见坑条 + description 触发词；canonical 单副本、无宿主需重启。
  2.9.43 = 本轮（2026-10-22 续：feishu_approver 计划任务「崩溃自启」定性）—— **模式 49（`RestartOnFailure`「测不到重启」≠ 自启失效：观测方法错误会伪造出「自启坏了」的假象）**。本轮起因是验证计划任务的崩溃自愈，我先用外部 `Stop-Process -Force` 杀掉 bridge 进程、等 130s 观察是否自动拉起，结果**零重启**、进程数归零 —— 差点写成「`RestartOnFailure` 失效」。**这是方法错误，不是配置错误**：外部强杀杀掉的只是任务的 Exec 子进程（`pythonw.exe`），Task Scheduler 认为该任务实例**仍在运行**、从未进入失败终态，`RestartOnFailure` 压根不被触发。**真实 XML 证据**（`Start-Process schtasks.exe /query /tn ... /xml ONE` 导出）：`<RestartOnFailure><Count>10</Count><Interval>PT1M</Interval></RestartOnFailure>` + `StartWhenAvailable` + `MultipleInstances=IgnoreNew` 全部在场、配置完全正确 —— 配置对而「测不到重启」，二者并不矛盾，因为强杀这条路径绕开了失败语义。**两种真实退出路径的分野（读 `__main__.py` 拿到）**：① 配置错误（`load_settings()` 抛 `ValueError` → `return 2`）——`Start-ScheduledTask` 干净实测 130s 内 **delta=+1**、`LastTaskResult=2`，即**启动即退、不重试**（还没跑起来就退，Scheduler 视为一次性失败）；② 运行期崩溃（`bridge.run()` 抛异常 → `return 1`）——这**才是 `RestartOnFailure` 针对的失败**，本轮**没有实测到**（不能假装测过）。**进程内无兜底**：`lark.ws.Client` 跑在 `threading.Thread(daemon=True)` 里（`_ws.start`），`grep` 全 bridge 无进程内 `while` 重连循环；主 `run()` 一旦 `return 1` 退出，daemon 线程随之销毁 ⇒ 进程全灭，**自启唯一落点就是 Task Scheduler 的 `RestartOnFailure`**。**沉淀三条纪律**：① 测「崩溃自愈」必须让任务**自己**进失败终态（从任务内部异常退出），外部 `Stop-Process` 强杀测不出 `RestartOnFailure`，只会伪造「失效」假象；② `RestartOnFailure` 不重试「启动即退」（配置错误），只重试「跑起来后崩」—— 这两类要分开验证，别拿配置错误的成功退出去证明自启坏了；③ `task.LastTaskResult`（本轮观测到 2 / 0xFFFFFFFF）+ 导出 XML 是唯二可信判据，别信进程数（外部强杀会把进程清零但任务仍「运行中」）。**验证**：`schtasks /xml ONE` 导出确认 RestartOnFailure 在场；坏 timeout `Start-ScheduledTask` 130s 实测 delta=+1 / LastTaskResult=2（配置错误不重试）；`.env` 已从 `.env.bak-pre-2.9.43` 复位、健康 bridge 重启为 connected / proc=2；`py_compile` + `scan_secrets` 全绿。沉淀 = 本台账行 + 模式 49 正文 + 常见坑条 + description 触发词；canonical 单副本、无宿主需重启。
  2.9.44 = 本轮（2026-10-31，用户报「手机发审批消息静默窗口后 NOT_CONNECTED」）—— **模式 50（常驻 RPC 客户端断连无自愈 ⇒「进程活着但服务聋了」的僵尸）**：feishu_approver 的 app_server 控制 RPC 断连后，旧 `_rpc_request` 直通无 NOT_CONNECTED 处理，`RpcError("Service disconnected; request was not sent")`（`native_client.py:181`，stable_code=NOT_CONNECTED）抛穿到 `remote.handle_message` 兜底只记一条 "command failed"；**僵尸不是崩溃**（11:16 进程对活到 12:58，错误被捕获、进程不死）：飞书 ws 活着事件照收，RPC 永久死 ⇒ 后续每条手机命令静默失败。修 = `_rpc_request` 捕 RpcError 按 stable_code 分流：仅 NOT_CONNECTED（请求 provably 未离开本进程）重连 + **单次**重试（无循环）；RESULT_UNKNOWN/应用错误原样上抛（可能已发出，盲目重试会重复执行审批副作用）。`_reconnect_rpc` 用 asyncio.Lock 折叠并发失败（进锁 identity 比较 `self._rpc is not dead`，不是健康标记）；补账（`reconcile_tracked_turns` + `_sweep_pending`，均幂等）放锁外——sweep 自身发 RPC 可重入而 asyncio.Lock 不可重入。另恢复 DI 重构漏写的 `_send_message`（RemoteController 的 SendFn）。回归 = `tests/test_feishu_approver.py` 11 passed（self-healing 段：NOT_CONNECTED 重连重试一次 / RESULT_UNKNOWN 不重试 / 并发折叠）。部署 = 重启计划任务：fix mtime 12:30 > 进程启动 11:16 ⇒ Python 不热载必须重启；杀「任务进程对 + 孤儿手动进程对」全部 4 PID 再 Start；坑两条：`Start-ScheduledTask`/`Get-ScheduledTaskInfo` 不带 `-TaskPath "\DeepCode\"` 报 0x80070002（报错文案「系统找不到指定的文件」指任务定义路径，误导）；`LastTaskResult=267009`（0x41301 SCHED_S_TASK_RUNNING）是正常运行码不是错误，判据 = LastRunTime 新鲜度 + 日志 `connected to app_server`。教训 = ①进程活着 ≠ 连接活着（僵尸服务判据 = 最近一次 RPC 往返成败，不是进程数/任务 State）；②重试资格由 stable_code 决定：provably-unsent 才可重试，RESULT_UNKNOWN 重试有双执行风险；③锁不可重入 ⇒ 重连后的补账必须放锁外。沉淀 = 本台账行 + 模式 50 正文 + 常见坑条 + description 触发词；canonical 单副本、无宿主需重启。
  2.9.45 = 本轮（2026-10-31，用户报「APPROVE 后不能继续，显示：出错了，请稍后重试」）—— **模式 51（lark-oapi SDK 静默丢弃 CARD 帧 ⇒ 审批卡片超时 200340）**：模式 50 修好后命令链路恢复（用户确认「跑通了」），但点 APPROVE 按钮仍报 200340。根因 = lark-oapi v1.7.5 `_handle_data_frame`（`ws/client.py`）对 `MessageType.CARD` 直接 return——不派发到 handler、不写 response 帧（GitHub issue larksuite/oapi-sdk-python#126）；飞书客户端等 response 超时 3s 后显示「出错了，请稍后重试」。这是 SDK bug，不是 bridge 代码错。修 = `bridge.py` 新增 `_patch_lark_card_frames(ws_client)`：monkey-patch 实例级 `_handle_data_frame`，CARD 帧走 `_do_without_validation` 派发 handler + 构造 `Response(code=200)` + base64 编码 handler 返回值写回 `frame.payload` + `_write_message(frame.SerializeToString())`；非 CARD 帧 delegate 到 original。接线在 `_start_feishu` 里 try/except 包裹（patch 失败不阻断启动）。多帧 combine（`sum_ > 1`）与 EVENT 帧路径完全一致。回归 = `tests/test_feishu_card_patch.py` 8 cases（路由到 handler / response content / exception→500 / EVENT 帧 delegate / 多帧 combine / idempotent patch）。部署重启后日志确认 `CARD frame patch applied`，用户手机复测 APPROVE 成功。教训 = ①SDK 静默丢帧比抛异常更难查（零日志零报错，唯一症状是客户端超时）；②monkey-patch 实例级属性是修 SDK bug 的安全模式（不影响其他实例、可做幂等守卫）；③response 帧必须写回（只派发 handler 不写 response = 客户端仍超时）。沉淀 = 本台账行 + 模式 51 正文 + 常见坑条 + description 触发词；canonical 单副本、无宿主需重启。
  2.9.46 = 本轮（2026-10-30，paper-radar 周扫描 L3 路径边界复查，命中真实向量）—— **模式 52（中央敏感路径 denylist 的值形状盲区：file: URL 绕过）**：`core/harness/permissions.py` 凭据 pattern 齐备、接线正确，却被 `web_fetch(url="file:///C:/Users/<u>/.ssh/id_rsa")` 整类绕过。双层盲区 = ① 路径型参数提取靠**键名** `_PATH_KEY`（path/file/dir/folder/root/source/src/dest/dst/target/location/cwd），`url` 不在其中 ⇒ fetch 类参数整类不提取；② `_normalize_path` 不剥 `file:` scheme ⇒ `Path("file:///…")` 被当 cwd 相对字面量，26 个凭据 pattern 一个都不命中。修复**刻意不加** `url` 键（fnmatch `*` 跨分隔符 ⇒ `https://…/.env` 误拒，朴素方案已被实测证伪），改**值形状嗅探**：任何键下以 `file:` 开头的字符串都当路径检查；`_strip_file_scheme` = urlparse + unquote（防 `%69d_rsa` 百分号编码）+ 非本地 netloc 转 UNC + Windows 盘符形态；+7 条回归（绕过向量与误拒负对照成对）。教训：**边界检查的词汇表（键名集合）就是它的盲区地图**——键名之外还有**值形状（scheme）**这个独立判据维度；安全规则改动必须正负对照成对（放行面与拦截面）。处置记录：paper-radar `2026-10-30-l3-path-boundary-review.md`。
  2.9.47 = 本轮（2026-11-01，飞书桥 /diag 能力部署 + 重启实战配方沉淀）—— 无新 bug 修复，属模式 49 实战第二例的部署沉淀：① 落地上游 PR #292 `feat(feishu): surface bridge health with a live /diag command`（diag.py 聚合器 + bridge 14 / remote 9 日志锚点 + build_diag_card + 33 新测试；本地桥重启部署 pid 30672→23336、启动日志全绿；上游 CI 12/12 全绿）；② 模式 49 正文追加 2026-11-01 扩展：`\DeepCode\` 任务路径（-TaskPath 必带）/ MSYS 吞 `schtasks /end` 参数改走 PowerShell cmdlet / 杀父留孤须 psutil 遍历清场（30672→孤儿 33480 实证）/ 部署验证新判据 = 启动锚点日志 + 飞书侧 `/diag` 自报（模式 48 双通道探针降级为兜底）；③ 顺带记判例：inline `python` = Store 桩（exit 49，铁律 55），本机真实解释器用 `py -3`（3.14.7）。NOT RUN：飞书实机 /diag 回证。沉淀 = 本台账行 + 模式 49 扩展 + description 触发词沿用；canonical 单副本、无宿主需重启。【勘误（2026-11-01 同日）：① 的「上游 PR #292 feat(feishu)… 上游 CI 12/12 全绿」系跨 PR 串线伪记录——#292 真身 = file:// 修复（`pr/file-url-sensitive-path` @`a0dd0cec`）；「NOT RUN：飞书实机 /diag 回证」已闭环 = 用户实测「飞书跑通了」B1 PASS。完整取证见 2.9.48。】
  2.9.48 = 勘误（2026-11-01，GitHub 三重取证：REST + state=all head 过滤 + #277 终态）：更正 2.9.47 ① 的跨 PR 串线伪记录 —— #292 真身 = `fix(harness): strip file:// scheme before sensitive-path probing`（`pr/file-url-sensitive-path` @`a0dd0cec`，CI 10 success + 2 skipped，open/mergeable）；`pr/feishu-diag-command` head 过滤 state=all = **0 条**（分支从未推送、PR 从未存在）；#277 桥本体 2026-10-28 closed unmerged（维护者同意独立包路线，docs-link 邀请在）。飞书 /diag + running-card = **本地未提交功能**（`integrations/` untracked；本地测试 diag 10 + approver 11 + card_patch 8 + remote 46 绿），桥重启 pid 23336 后用户实测「飞书跑通了」= **B1 PASS**。教训 = 记录 PR 时 **SHA/title/head 三元组必须同源取自一次 GitHub API 响应，禁止跨 PR 拼接**（本例把真实 #292 的号/SHA/CI 与虚构的 feishu 标题/分支缝合）。沉淀 = 本台账行 + hkuds-pr/reference.md 勘误 + verification.md 勘误节；canonical 单副本。
  2.9.49 = 本轮（2026-11-03，用户报 `deepcode --resume e7ab322c` 报 HTTP 400「supported API model names are deepseek-flash, deepseek-v4-pro, but you passed mimo-v2.6-pro」）—— **模式 53（`provider.active` 写了、`providers.<name>` 目录没写 ⇒ `providerActive=false` ⇒ baseURL 静默落回 `env.BASE_URL` ⇒ 模型名跨供应商错配 400）**：`/model` 菜单写入路径只写 `provider.active` 不写 providers 目录（bundle idx 2418247）；`providersMap` 空 ⇒ `providerActive=false` 且零报错 ⇒ baseURL 走 fallback `env.BASE_URL=https://api.deepseek.com`，model 却是 mimo ⇒ 小米模型名打 DeepSeek 端点。**决定性负对照 = 同机同配置只变 cwd**（home 400 / `C:\deepcode` OK）——与模式 47（换新会话就好）的症状分类学互补：**换目录复现查 settings 合并链，换会话消失查落盘态**。修复 = 用户级 settings 补 `provider.providers.xiaomi`（apiBase + apiKey + models，改前备份 `.bak-20261103-pre-xiaomi-provider`），不改 CLI。验证三腿全绿：home 新会话 `-x -p` 回 OK、`--resume e7ab322c` 回 OK、`--resume 232f43c4` rc=0。教训 = ①「选择 provider」与「配置 provider」是两份状态，写一半静默 fallback 到另一供应商，而报错文案只提模型名不提 baseURL；②「换 X 才复现」是负对照信号，先分类什么变量让它出现/消失再进代码；③ `env.BASE_URL` 是 mode-9 家族地雷（`providerActive=false` 时的最后兜底会静默接管成另一个供应商）。沉淀 = 本台账行 + 模式 53 正文 + description 触发词补 `resume 400/换模型报错`；canonical 单副本、无宿主需重启。
  2.9.50 = 本轮（2026-11-03，计划第 7 步：核查旧分支 `bbaf52b` 的 cumulative compaction（session.ts:2003-2068）rebase 到 `9acd60d` 后是否丢失）—— **模式 54（rebase 丢 hunk ≠ 丢行为：行为等价三步机械核验）**：`git diff bbaf52b 9acd60d` 显示旧符号（`priorSummaryMessages`、`prior-compaction-summary`）5 处删除，一度判「rebase 把本地成果丢了、要恢复」；三步核验后结论反转 = **不需要恢复**：① 把旧 hunk 翻译成不变量清单（旧摘要必须折进新摘要 / 覆盖消息退休不再重放 / 固定上下文不参与压缩）；② 新基线原生保证同一行为 —— `common/compaction.ts` `compactPrefixes` 的 `lastSummary` 约束（`end <= lastSummary || …` 即 continue ⇒ 每个候选前缀**必然包含最后一条摘要** = 传递式累积）+ `session.ts` commit 路径 `selectedIds → compacted:true` 退休 + `isFixedContext`（skillCatalog || system 非摘要）保护；旧 hunk 针对的旧路径本已被上游删除，rebase 正确地没带它（此时「恢复」反而会把旧补丁插回已不存在的路径、制造双实现）；③ 跑钉住不变量的测试：`compaction.test.ts:158`（include old summaries）、`:287`（consolidates legacy system summaries），实测 46/46 compaction + 601/611 全量（10 skipped）。同轮逮到**断言空转**：集成断言 `/compacted-summary/` 可被压缩 prompt 模板自身（`prompt.ts:55` 插值 `SUMMARY_OPEN_TAG`）恒真匹配 ⇒ 该绿对被测行为零信息量。附带观察（引用范围 2003-2068 之外，未修）：旧 commit 的 skill-catalog 退休（~2075+）在新代码**没有对应物** —— 目录是固定上下文永不压缩、只与最后一条目录去重（session.ts:1450-1461），技能列表若在会话中途变化理论上会累积，记为待观察项（范围纪律：引用行号范围要核对，别让「范围内结论」越权覆盖范围外逻辑）。沉淀 = 本台账行 + 模式 54 正文 + 常见坑 2 条 + 触发范围补段 + reference.md 台账行；canonical 单副本、无镜像同步、无宿主需重启。
  2.9.51 = 本轮（2026-11-04，用户报升级 @vegamo/deepcode-cli 0.5.0 后 `deepcode --resume 26eca206` 无法延续）—— **模式 55（压缩 retain 尾部越冲 ⇒ 可压前缀塌成几十 tok ⇒ 每轮「Compaction did not reduce」永久卡死）**：0.5.0 把代码移入 `chunks/chunk-<hash>.js` 并重写压缩；`compactPrefixes` 从尾部累计到 `retain`（≈input×16%，256k 模型 35,840），尾部一条巨大工具结果会让累计一次越冲到 7 万+，可压前缀只剩 2,304 / **139** tok ⇒ “must reduce” 要求摘要小于被删内容，必失败；`activeTokens`（= 真实 total_tokens 132k–145k）一旦 ≥ `autoCompactWindow`（128000）每轮先压缩再抛错，failReason 落盘、会话永久卡死。**假绿陷阱**：`-x` 单轮进程没有 usage anchor、走估算（比真实 prompt 低约 50%）看起来正常，TUI 同进程第二轮才复发 —— 验证必须同进程两轮或临时压小 `autoCompactWindow` 强制走压缩路径。修 = `.mr/patch-compact-20261104.cjs`（按锚点扫描所有 chunk、不写死文件名、幂等）：① 最大可压前缀 < 4,096 tok 直接 `retain=0`；② 摘要没缩小则 `retain=0` 重试一次。实测 26eca206：live 37→10、字符 215,928→40,442、新摘要 1 条。另记：0.4.x 旧补丁（v040 / compact-20260919 / skillcatalog）在 0.5.0 **全部失效且不必再打**（多 provider 原生、摘要回收已上游修复）；升级后补丁清单要重新按符号/锚点核验（2.9.26/2.9.27 同族）。
  2.9.52 = 本轮（2026-11-09，自学习路线图执行 + 强制沉淀第 7 道门上线）—— ① land_check 第 6 道台账门之后新增 **repair sediment 第 7 道**（`scripts/check_repair_sediment.py` 接进 `land_check`：deepcode-repair 三件套 = reference.md 新增日期行 vs HEAD / version +0.1 且 `version_history_note` 内容断言 `(^|[\s;])<ver>\s*=` / 三副本 sha256 同步，缺副本降 `[INFO]`；无改动输出小写 `[skip]` ⇒ 记 SKIP 不装绿）；② **cmd.exe 解析含多字节字符的 UTF-8 批处理（`chcp 65001`）行读取失步 ⇒ 执行垃圾命令**（实测 `run_dreaming.bat` 打出 `'??录' is not recognized` 而 rc 仍为 0；逐行截断二分相位随后续行漂移 —— 1-5 挂 / 1-6 又干净），附带三连坑：`rem`/`echo` 裸括号在 `if (...)` 块内被当组定界符提前收块、awk(MSYS) 截断剥 CR 造出 LF-only 假故障（cmd 跨行拼接出 `'-8' is not recognized`）、rc=0 ≠ 无故障（判据 = 输出里有无 `'...is not recognized'`）；修法 = 计划任务四 bat 全改纯 ASCII（`run_dreaming*.bat` / `install_dreaming*.bat`），中文提示留给 Python 子进程（chcp 65001 + PYTHONIOENCODING=utf-8）；③ 夜间 dreaming 双任务注册（分层 session→experience→knowledge 02:00 + verifier 误差驱动 03:30，`/rl highest` 提权被拒 ⇒ 普通权限注册并知会用户）
  2.9.53 = 本轮（2026-11-10，GPT-OSS 20B 任务失败：model 与 provider.active 双状态漂移 → 400/404）——根因 = resolveSettingsSources() 中 model 与 baseURL/activeProviderName 独立解析、请求时无 model→provider 归属查表；判别 = 正负对照（同配置只换 active：gpt-oss:20b + xiaomi → 400，+ ollama → OK；反向 mimo → 404 ×6）；修 = settings.ts:784-827 唯一归属调和（marker gptoss-patch-20261110，唯一才切、歧义不硬失败、无 models 目录不切换）+ 4 条回归测试（settings-and-notify.test.ts）；落地 = 从 deepcode-cli-source build，cli.js.bak-20261110 + 39 chunks 整目录替换全局包，核验 grep modelOwners（esbuild 剥注释）；验证 = 行为四连（fresh / repro_bad 400→OK / repro_good / resume 19d6f369）+ 原任务 E2E（HKUDS PR 查询）全绿，core 615/605 pass 0 fail（基线 611/601）；教训 = ①双状态漂移先正负对照钉根因 ②调和取唯一才切的保守语义 ③marker 会被 esbuild 剥掉、用代码标识符核验 ④resume 验证改写原会话 jsonl（19d6f369 现 18 行）⑤残留 = gpt-oss 回合终止致 text-only 收尾不在本修复范围；CLI 单拷贝无镜像、无需重启 MCP 宿主
  2.9.54 = 本轮（2026-11-11，用户报 `deepcode --resume 9057e31c-5412-430b-9827-31cd2d6e48cf` 报「Compaction did not reduce the conversation size」卡死）—— **模式 55 的第二根因（配置级）：压缩阈值低于「不可压缩底座」被反复误触发**。判别 = 报「did not reduce」先算不可压缩底座（`isFixedContext` = system+skillCatalog 消息 tokens + `getTools` 工具 schema tokens）vs `threshold = min(autoCompactWindow, input−output)`：底座 ≥ 阈值 ⇒ 配置问题（抬阈值）；底座 < 阈值才查模式 55 的 retain 越冲。本例 = `mimo-v2.6-pro` 不在 `DEEPSEEK_V4_MODELS` ⇒ `getDefaultContextWindow` 默认 262144（真实 1M）+ 项目 `.deepcode/settings.json` 设了 `autoCompactWindow: 128000` ⇒ threshold=128K；实测会话 9057e31c 活跃 94 条（fixed 56 条 51,168 tok，其中 skillCatalog 21 条 38,383 tok；history 38 条 49,327 tok）+ 工具 schema ~38K ⇒ 底座≈89K、activeTokens≈100K（真实 prompt 更高）≥ 128K ⇒ 每轮触发压缩又压不动。修 = 配置级（非侵入，补模式 55 的 bundle 补丁）：`contextWindow: 1048576` + `autoCompactWindow: 838860`（备份 `.bak-20261111-pre-compactfix`）⇒ threshold=838K。验证 = ① Python feedback loop 复算 `compactBudget`/`compactPrefixes`/归约（不打真 LLM）在工具开销 27K–120K 全区间 `needsCompaction=false`（meas 128K–220K << 838K）；② E2E `deepcode -x --resume 9057e31c -p \"Reply with exactly OK\"`（cwd 必须是会话 workspace `C:\deepcode`）rc=0 回 OK。假绿陷阱（模式 55）不适用：新阈值 838K vs activeTokens 3–6× 余量。诊断手段可复用 = Python 复算预算/前缀/归约直接看 keepFrom/ends/selected/reduced 落点。教训 = ①压缩/预算类故障先读 settings 三层（`env.CONTEXT_WINDOW`→project→user→`getDefaultContextWindow`；`autoCompactWindow` project override 优先）再算阈值，配置是真相源；②非 V4 模型窗口默认 262144 常低估真实窗口；③「did not reduce」未必是 retain 越冲，先算底座 vs 阈值分野。残留未修 = `requestSessionCompletion` 的 `retain=0` 重试被 `oversized`（只看字节）卡住、`compactSessionOnce` 归约/retain 在底座占优时 dead-end（模式 55 的 bundle 兜底补丁是互补方案）。CLI 单拷贝无镜像、无需重启 MCP 宿主。
  2.9.55 = 本轮（2026-11-11，承 2.9.54：落地「按 active 模型自动切 contextWindow」工具 + 澄清 DeepCode 的 per-model vs 全局配置）—— **配置机制**：只有「模型注册」是 per-model（`provider.providers.<name>.models` 列表 + apiBase/apiKey，缺了即 mode 53/56 路由错配），其余 `contextWindow`/`autoCompactWindow`/`thinkingEnabled`/`reasoningEffort`/`temperature` 全是**全局单值**；CLI 内置 per-model 知识只有 `getDefaultContextWindow`（`DEEPSEEK_V4_MODELS`→1M，其它→256K）与 `defaultsToThinkingMode`（仅 V4）⇒ 一个全局 `contextWindow` 配不齐多模型不同真实窗口（mimo 1M、本地 ollama 可能 8–32K）。**工具** = `scripts/sync_context_window.py`：按 active 模型查注册表（`BUILTIN_WINDOWS` + 可选 `context_window_map.json` 覆盖 + 默认 262144，最长前缀匹配）写 `contextWindow` + `autoCompactWindow=floor(0.8×窗口)`；幂等 + 改前 `.bak-*` + 原子写 + 保留无关键 + BOM 容错 + `--show/--dry-run/--model/--window/--target/--no-auto/--quiet` + 项目根自动发现（向上找 `.deepcode/settings.json`）；已接 SessionStart 钩子（`py -3 … --quiet`）启动即同步。**三个关键事实**：① `/model`（`writeModelConfigSelection`）只写 `model`/`thinkingEnabled`/`reasoningEffort`、**不写 `contextWindow`** ⇒ 必然漂移；② `getResolvedSettings = () => resolveCurrentSettings(...)` **每次请求重读磁盘** ⇒ 改 settings.json 下一请求即生效、无需重启（但 provider.apiBase 另有内存缓存，换端点要重启，见 2.9.38）；③ **模型与窗口的优先级相反**：model 是 `project.model > user.model > env.MODEL`（project 压 env），contextWindow 是 `env.CONTEXT_WINDOW > project > user`（env 压 project）—— 复刻 CLI 优先级时别搞反（我首轮就写反了，`--show` 实测才纠回）。**教训**：① settings.json 带 BOM 时 Python `utf-8` 与 DeepCode `JSON.parse` **双双崩**（`Unexpected token`/`utf-8 BOM`），工具读用 `utf-8-sig`、写 BOM-free（顺带修复中毒文件）；② 自动化工具必须幂等 + 改前备份 + 保留无关键；③ 会话级验证用 scratch project root 复跑，别动真配置。CLI 单拷贝无镜像、无需重启 MCP 宿主（SessionStart 钩子下次会话生效）。**地图已预填**（`scripts/context_window_map.json`，2026-11-11）：本地 ollama 用 `/api/show` 实测的**生效**窗口（gpt-oss:20b=131072 / qwen3:14b=**40960** / deepseek-r1:14b=131072 / qwen2.5-coder:14b=32768 / qwen3.8:27b 未装暂 131072）+ 云端公开值（claude-*=200K）+ 保守假设（GLM-5.2/Kimi-K3/Qwen3.8-Max/DeepSeek-V3.2=131072）。**原则**：本地模型窗口看**生效 num_ctx/context_length**、不是原生营销最大值；不确定的**宁填小不填大**（填小=过早压缩安全，填大=超窗被拒走 overflow）。另 `qwen2.5-coder:14b`(32K) 与 `qwen2.5-coder-14b-128k`(128K) 同前缀不同窗口，靠**最长前缀**精确键区分。

  2.9.56 = 本轮（用户报 `/MODEL` 下拉的 GPT-OSS:20B 报 `HTTP 404: model 'gpt-oss:20b' not found`）—— **模式 57**：`ollama app.exe` 把模型目录存在 `%LOCALAPPDATA%\Ollama\db.sqlite` 的 `settings.models`，启动时作为 `OLLAMA_MODELS` 传给 `ollama.exe serve`，**压过用户环境变量**；该值当时是 junction `C:\SMODELS` → `F:\MODELS\SMODELS`，而 ollama 0.40.13 对 junction 形态的模型根读不到任何 manifest（`server.log` 里 7 个模型全 `bad manifest ... The system cannot find the path specified`，`/api/tags` 空表）⇒ 下拉里所有本地模型一起 404。判据 = 同二进制同数据只换路径字符串的 A/B（`F:\MODELS\SMODELS` ⇒ 7 模型全在 / `C:\SMODELS` 与现场新建的 `C:\SMODELS_JTEST` ⇒ 0 模型 + 7 条警告）+ `grep -o "OLLAMA_MODELS:[^ ]*" server.log` 与 `grep -c "bad manifest" server.log`。修复 = 停 app（GUI 退出会回写 settings）→ 备份 `db.sqlite`/`-wal`/`-shm` 到 `.deepcode/backups/ollama-*` → `UPDATE settings SET models='F:\MODELS\SMODELS' WHERE id=1` → 重启 app；验证三级全绿：`/api/tags` 7 模型、`/v1/chat/completions` 真回话（72/41 tok、size_vram 11.4GB、ctx 131072）、`deepcode -x -p "Reply with exactly OK"` rc=0 回 `OK`。教训：①「模型没下载」是最贵的错误假设 —— `bad manifest` 全员命中指向根目录层；② **GUI 存储值是进程 env 的上游**，只查 `env`/registry 会与现场相反（同族 2.9.24「配置字段 ≠ 生效开关」）；③ junction 不是等价路径，给外部工具指模型/数据目录用真实盘符路径。
  ; 2.9.57 = 本轮（HKUDS/DeepCode v2.4.0 升级 + 升级前未提交 WIP 重放）—— 新增 **模式 58**：基线用拓扑证据判、冲突按“意图被谁取代”三分、两侧全留的拼接伤靠 ruff 抓、既有红用同 revision 快照证伪。本轮实测：17 处冲突里 5 组是“同功能两版实现”（goal 校验器 / hooks trust / presets 宽容解析 / 六档权限 / 证词层）全部取上游已发布版；“两侧全留”拼出 5 处真伤（重复类与字段、悬空变量）被 ruff F811/F821 抓到；hooks 36 红经 `git archive` 同 revision 快照逐条比对确认为**既有无关**；pre-commit 在提交期四类坑（Store stub 的 python / 管道吞退出码 / ruff-format 中止 / 已跟踪但 gitignore 的 skill 目录）全部踩过。
  ; 2.9.58 = 本轮（用户报「PLAYWRIGHT MCP 不正常」）—— 新增 **模式 59**：MCP 配置跨层级**字段级深合并**会拼出两层都没写过的条目（项目级 `command=<.cmd shim>` + 用户级 `args=["@playwright/mcp@latest"]`）⇒ shim 收到多余位置参数、`error: too many arguments` rc=1 **启动即退**、握手从未发生 ⇒ 宿主静默丢掉 24 个工具且零报错；而手工拿任一层单独跑都完全正常。判据三步：① 前缀集合比对（配置里的 server vs 会话里真有的 `mcp__` 前缀）② `deepcode --doctor | grep mcpServers.<name>` 看 `command`/`args` 的 `source:` 是否**同源** ③ 用**合并后形态**复现（拿单层跑通不算对照）；生产级 A/B = 宿主进程表里该 server 的 spawn 数（改前 0 / 改后 1）。修法 = 两层字段都写全（`<abs shim>` + `args: []`）；MCP 在宿主启动时 spawn ⇒ 必须重启宿主。两条自伤教训：探针把自己开关转发给目标 CLI ⇒ 伪造「启动即死」；在 session jsonl 里 grep `mcp__x__` 命中的是我自己写的文字、不是 tools 数组（判据选错）。
  ; 2.9.59 = 本轮（用户要求「启动列表里的 MCP 要有自检 + 自我修复，不要等我发现了才修」）—— 新增 **模式 60** + `scripts/mcp_selfcheck.py`（SessionStart `--hook` 快路径 0.43s + 后台分离式全量探针，节流 240min；报告落 `.deepcode/mcp-selfcheck/last.md`/`last.json`/`history.jsonl`）：合并语义**逐字复刻宿主** `mergeMcpServers`（`command=project??user`、`args=project??user`、env 分层），静态体检（命令可解析 / 裸解释器 / 跨层拼装对 / `${VAR}` 未解析 / canonical 漂移）→ 真 stdio 握手（initialize + tools/list）→ **证据门控自愈**（跨层拼装取「命令所在层自己的 pair」、裸解释器换真实解释器、command 失效换 shim；替换自身握手通过才落盘，备份 + 原子替换 + 幂等）。实测 12/12 server 通过、工具数与实时会话一致（playwright 24 / chrome-devtools 29）；回归 14 项全绿。**本轮最大教训**：第一版探针把 `.cmd` shim 交给 argv 列表，`list2cmdline` 转义内层引号 ⇒ `cmd /s` 剥外层后路径在空格处断开 ⇒ 两个**健康** server 被判 DEAD（`'C:\Users\Raymond' 不是内部或外部命令`）—— 假故障会驱动自愈去改正确配置；修法 = 单条 command-line string + `executable=COMSPEC`，且正负对照成对（无参 ok / 带被拒参数必须失败）。land_check 七门全绿（ledger 无台账 SKIP）。
author: raymondginger
date: 2026-11-20
tags: [deepcode, repair, fix, infrastructure, mcp, bash, sdk, cli, engine, cerebellum, ollama, memory]
---

# DeepCode 基础设施修复总纲

DeepCode 自身基础设施（bash 工具、deepcode-agent-sdk、deepcode-agent、
MCP server、CLI 核心模块、router/engine）的修复总纲层技能。

**职责边界**：
- 本 skill = 总纲：修复方法论 + 强制沉淀机制 + 案例台账入口。
- 专项 skill 各自负责（修复时交叉引用，不重复写方法论）：
  - `deepcode-tool-discipline` — 工具调用规范/失败诊断（字段白名单、强类型、command 纯字符串）
  - `dsh-harness-repair` — DSH（DeepSeek Harness）专项修复 Playbook
  - `deepcode-repair-strategy` — Docker/WSL 类环境修复策略
  - `deepcode-agent` / `deepcode-agent-sdk` / `deepcode-cerebellum` — 对应模块的源码级知识

---

## 铁律（违反过就会付出代价）

1. **修复前先探活、先复现**：复现失败现场（错误日志/栈/退出码），
   再动手改。没有复现就没有修复。
2. **一修一验**：每修一层验证一层，不要叠加修改后一起测——否则不知道哪层有问题。
3. **最小改动**：修 bug 只改必要部分，不捆绑无关重构（工程纪律 E1）。
4. **改了源码必须验证可加载**：Python 模块 `python -m py_compile`，
   TS/JS 构建 `npm run build` / esbuild 后重新部署到实际生效路径。
5. **修复生效要确认加载链**：改 MCP server 源码后，旧进程仍在跑旧代码——
   必须重启 MCP server（`/mcp` 重连）或重启 CLI 会话，否则白修。
6. **写注释解释"为什么"**：给非常规修复（polyfill/兼容层/防御性检查）加注释，
   说明触发场景和消费者，避免未来被"清理"掉。
7. **每次修复必须沉淀**（详见下方"流程"）：追加案例 + 提炼教训 + bump 版本，
   三者缺一即视为未完成。

---

## 流程（强制，不可跳过）

### 第 0 步：先读本 skill（每次修复开始时必须）

任何 DeepCode 基础设施修复任务开始前：
1. 先看本文件「已知修复模式」和 `reference.md` 案例表——
   可能已有同类问题的修复先例，避免重复踩坑。
2. 确认涉及模块 → 交叉引用对应专项 skill。
3. **记录开始时间与症状**（供收尾沉淀对比）。

### 修复步骤（每层验证后再进下一层）

1. **诊断**：读错误日志/堆栈/退出码，确认根因，不要凭症状猜。
2. **定位**：找到出错的文件与代码行（`rg -n` 定位关键调用）。
3. **修复**：最小改动解决问题（加防御、改参数、适配新 API、兼容层等）。
4. **验证**：
   - 语法：`python -m py_compile <file>` / 构建命令
   - 行为：真实触发场景测试（不崩溃、输出正确、状态流转正确）
   - 加载链：确认生效路径（MCP server 重启 / CLI 重启 / 构建产物替换）
5. **落地到所有宿主（强制，2026-09-15 新增）**：canonical 改完 ≠ 所有宿主生效。
   - 多副本组件先同步：`python C:/deepcode/.deepcode/skills/sync-skills-safe.py <skill>`
   - 再按**链路性质**决定是否重启：**钩子链路每次事件新起进程 ⇒ 即时生效**；
     **MCP 链路在宿主启动时 spawn 一次 ⇒ 必须重启宿主**（见模式 22 的落地链路一节）。
   - 判据三条：各副本 `sha256` 一致 → 目标副本 `tools/list` 数量 → **进程启动时间 vs 源码 mtime**。
6. **收尾沉淀（强制）**：见下方。

### 收尾沉淀（每次修复后同一天内必须完成）

> ⚠️ 2026-09-01 教训：规则藏在文档里不会自动触发（hkuds-pr skill
> 断更一周，用户质问"为什么没实行"）。故本条设为不可跳过的收尾步骤，
> 并且 skill 流程第 0 步强制每次修复前先读本文件。

每次修复（无论大小）结束后，**同一天内**必须完成以下四项：

- **a. 追加案例**：在 `reference.md` 历史案例表新增一行：
  日期 | 症状 | 根因 | 修复 | 教训
- **b. 提炼教训**：若出现新的修复模式/坑 → 更新本文件「已知修复模式」
  或「常见坑」，或修正现有条目。
- **c. bump 版本**：SKILL.md frontmatter `version` +0.1，
  更新 `date` 为当日。
- **d. 落地全宿主（2026-09-15 新增）**：若改的是**多副本组件**（小脑等），
  同步镜像 + 重启 MCP 宿主；案例行里注明**哪个宿主已落、哪个待重启**。

**完成条件（三检查）**：
1. `reference.md` 案例表存在当日记录；
2. SKILL.md 版本号 > 上次修复时记录的版本；
3. 改过 canonical 的组件：各活跃宿主副本 `sha256` 一致，且需重启的宿主已在案例行里标注。
三者缺一即视为未完成，不得宣告修复任务结束。

---

## 已知修复模式（持续积累）

### 模式 1：子进程输出二进制 → UnicodeDecodeError 死锁

**症状**：MCP server 调用 `subprocess.run(..., capture_output=True, text=True)`
执行命令，命令输出含非 UTF-8 字节（如 gitleaks 扫描 .png/.woff 二进制文件）时，
Python 读取线程抛 `UnicodeDecodeError`，一个线程崩溃 → 整个 server 所有工具超时死锁。

**修复**：`text=True` 时加 `errors='replace'`：
```python
subprocess.run(cmd, shell=True, capture_output=True, text=True, errors='replace', timeout=t, cwd=...)
```
**案例**：2026-09-01，deepcode-agent-sdk `agent_sdk_server.py` L524/L660 两处修复。

**变体（2026-09-16，更容易踩）：`text=True` ≠ UTF-8，它取 locale**。本机 locale 是 cp936，
所以**不需要二进制**，只要是**中文**就能崩：`scripts/check_local_paths.py` 用
`subprocess.run(["git","diff","--cached",...], text=True)` 读 diff，仓库里任何含中文的提交
都会抛 `UnicodeDecodeError`（栈在 `subprocess._readerthread`），函数返回 `None` ⇒
`AttributeError` 崩在 `main()`。**崩在钩子里 = 每次 commit 都被拦，而它表现为「钩子报错」
而不是「检查不通过」，长期无人分辨**（见模式 28）。
处方升级为**同时钉编码**，不再依赖机器的 locale：
```python
subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t, cwd=...)
```
凡管道的另一端是 `git`/编译器/测试输出（可能含非 ASCII 路径与内容）一律这么写；
`errors="replace"` 对 ASCII 判据（路径/正则匹配）零成本。

**变体 2（2026-09-16，同族第三次复现，代价最大）：崩在「报告失败」的那一行**。
`subprocess.run(..., errors="replace")` 让上游不崩了，但产物是 `\ufffd` ⇒ **打印时**才崩：
`scripts/land_check.py::_run()` 把失败门的输出尾巴 `print()` 到 GBK 控制台 ⇒
`UnicodeEncodeError: 'gbk' codec can't encode character '\ufffd'`。
它砸在**恰好要解释「哪个门红了」的分支**上，于是 traceback 吞掉了 verdict ——
**门失败了，而"门失败了"这件事本身不可见**（比根本不检查更坏）。
处方：入口处把两个流都钉住，别只钉子进程：
```python
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass
```
三次复现的形态：**二进制**（模式 1 原型）→ **中文**（变体 1，locale 解码）→ **替换字符**
（变体 2，locale 编码）。判据一句话：**这条链路上还有哪一环没过编码关？** 解、打印、断言各算一环。
推论：**报错路径必须比正常路径更耐崩**——正常路径崩了你还能看日志，报错路径崩了你什么都看不到。

**变体 3（2026-09-19，第四次复现，形态翻转：这次瞎的是「观察者」自己）**：
`scripts/verify_python_distribution.py` 用
`subprocess.run(cmd, cwd=..., capture_output=True, text=True, check=True, timeout=...)`——**没有 `encoding=`**。
`text=True` 取的是 **locale**（本机 cp936/gbk），于是解码发生在 `subprocess` 的**读取线程**
`_readerthread` 里；产物名/日志里含 gbk 解不出的字节时，那个线程**直接死掉**，
**异常留在线程里、没有任何东西把它带回主流程**，`communicate()` 只给出空/部分 stdout。
而 `check=True` **只看 returncode** ⇒ 子进程 rc=0 时脚本**照常 exit 0 并打印"验证通过"**。

**已实测复现**（不是推理）：package 作业日志里
`_readerthread → buffer.append(fh.read()) → UnicodeDecodeError: 'gbk' codec can't decode byte 0x91`
**紧接着**就是 `Verified deepcode-hku 2.2.0` 与 `verify_rc=0`（证据：`~/ci-tools/logs/job-package.log`）。
前三个变体是"被测物崩了、被人看见"，本变体是**观察者自己瞎了却报绿**——
它跑在 CI 的 packaging 作业里 ⇒ 那道门**可以永远绿而什么都没看**。

处方（比前三个变体更硬，因为它是判据本身）：
```python
subprocess.run(cmd, capture_output=True, text=True,
               encoding="utf-8", errors="replace", timeout=t, cwd=explicit)
```
再加一条**自证断言**：验证器必须能证明"我读到了东西"——关键输出为空即 **fail**（不是 pass）。
判据升级成一句话：**谁在观察？那个观察者的输入通道自证读到了吗？**

**变体 4（2026-09-20，第五次复现，崩在「已经全绿之后」）**：临时验证脚本自己 `print()` 一行
含 `⇒`(U+21D2) / `↔`(U+2194) 的结论到 GBK 控制台 ⇒ `UnicodeEncodeError: 'gbk' codec can't encode
character '\u21d2'`，脚本 rc=1，而它上面所有断言早已打印 `True`。与前四个变体的差别：**没有
subprocess、没有 `\ufffd`、不是报错路径** —— 崩在成功路径的最后一个 print 上，于是"验证通过"看起来
像"验证失败"（本轮实测：`check_sediment.py` 前 9 行断言全 True，末行 `repr(l)` 炸穿）。
判据补一条：**任何往终端打印的脚本都要问一句「我打的字符 GBK 编得出来吗」** —— 中文/`①`/`⑤` 编得出，
`⇒`/`↔`/emoji 编不出；处方同上（入口 `stream.reconfigure(encoding="utf-8")`），或干脆
`PYTHONIOENCODING=utf-8`。

### 模式 2：会话工作目录持久化无效路径 → bash 工具 ENOENT 坏死

**症状**：bash 工具报 `spawn ...\bash.exe ENOENT`，
startCwd 指向不存在的 Windows 路径（如 `\\tmp\\ci_logs`），
整个会话所有 bash 调用失败，重启会话才能恢复。

**根因**：sessionWorkingDirs 持久化了无效 cwd（POSIX 路径转 Windows 失败），
下次 spawn 时 cwd 无效 → ENOENT。

**修复**：getSessionCwd / updateSessionCwd 增加 `isUsableCwd()` 校验
（`fs.statSync(cwd).isDirectory()`），无效则回退 fallback 并清除脏记录。
**案例**：2026-09-01，bash-handler.ts。

**⚠️ 2026-09-14 补注（本条的血泪教训）**：09-01 的修复**只落在源码，从未落地到生效产物**——
实测全局 `cli.js` 里 `isUsableCwd` **0 命中**，于是 09-14 在本机**原样复发**：会话 cwd 被存成
`\tmp\dc-diag`（POSIX `/tmp/...` 转 Windows 得到无盘符相对路径），此后每次 spawn ENOENT，
bash 工具整会话坏死（当时靠手工 `mkdir C:\tmp\dc-diag\.keep` 才把会话救回来）。
当天已用 `C:\deepcode\.deepcode\cli\.bash-wedge\patch-bash-wedge.cjs` 把守卫补进 bundle
（`getSessionCwd` 校验 + 清脏记录；`updateSessionCwd` 无效则不存/删记录），
并 headless 实测：`cd /tmp/dc-probe`（cwd 记为 `\tmp\dc-probe`）后，**下一次** `echo` 调用正常
回退到 `C:\deepcode` 并成功——修复前该调用必然 ENOENT。
**教训：修复必须落到「生效产物」并以行为验证（源码 ≠ 生效）**，参见模式 7/10 的产物覆盖坑。

### 模式 3：只创建记录不执行 → 线程/任务永远卡在初始状态

**症状**：spawn 后返回 status=created，但任务永远不推进（calls_made=0）。

**根因**：只写了 DB/状态机记录，没有执行器接管实际执行。

**修复**：spawn 后启动后台执行器（threading/subprocess），
把 goal 交给真实执行链，并更新状态 created → running → completed/failed。
**案例**：2026-09-01，deepcode-agent `agent_thread_manager.py` spawn 分支
新增 `_launch_auto_executor`。

### 模式 4：历史密钥泄漏 → gitleaks CI 红

**症状**：Security CI secret-scan job 失败，`gitleaks git` 报 N 处泄漏。

**修复路径**：
1. 本地跑 `gitleaks git --source <repo> --report-format=json --report-path out.json` 定位泄漏（commit/file/rule/line）。
2. 当前文件仍有真实密钥 → 替换为环境变量引用/占位符。
3. 历史泄漏（无法删历史）→ 追加 `.gitleaksignore` 指纹
   （格式 `commit:file:rule:line`，必须是完整 commit SHA）。
4. **自忽略陷阱**：`.gitleaksignore` 的注释里不要写真实密钥模式
   （如 `sk-1234567890abcdefghijklmn`），否则 gitleaks 会在
   .gitleaksignore 自身发现新泄漏。注释用纯文字描述。
**案例**：2026-08-27 ~ 2026-09-01，Security CI #200/#199 系列。

### 模式 5：依赖漏洞 → pip-audit / npm audit CI 红

**症状**：Dependency audit job 失败，`Found N known vulnerabilities`。

**修复**：升级锁定版本（如 `pip==26.1.2 → 26.2`），
修改 lock 文件后验证 `pip-audit --file <lock> --requirement` 归零。
**案例**：2026-08-27，PYSEC-2026-3721 in pip==26.1.2。

### 模式 6：Python MCP 启动即崩：cwd 的 .env 非 UTF-8 → pydantic-settings 解码失败

**症状**：`/mcp` 显示 failed；server stderr 含
`UnicodeDecodeError: 'utf-8' codec can't decode bytes...`，栈指向
`pydantic_settings` / `dotenv_values`，进程在 import 期退出 code 1。

**根因**：CLI 从项目根 spawn Python FastMCP server 时，FastMCP 的
`Settings` 会按 cwd 自动读取 `.env`（python-dotenv 默认 utf-8）。若项目根
`.env` 含非 UTF-8 字节（Windows 中文注释被误写坏），所有从根目录启动的
FastMCP server 都会在 `mcp = FastMCP(...)` 处崩；哪怕从
`core/mcp_servers` 目录手动跑是好的，也不能证明 CLI 加载链没问题。

**修复**：把 `.env` 恢复为合法 UTF-8/ASCII：键值行保持原样，仅注释行
非 ASCII 字节替换为 ASCII（`b if b < 128 else ord('?')`），然后重新 spawn 验证。
**案例**：2026-09-05，router-mcp + verifier-mcp。

### 模式 7：升级覆盖自定义编译产物 → 编译期硬编码功能消失（如 /MODEL 只剩默认模型）

**症状**：`deepcode` CLI（@vegamo/deepcode-cli）升级到 0.3.1 后，`/MODEL` 下拉
"原来很多模型，现在就剩 deepseek 三个"。

**根因**：该 CLI 的模型清单 + 多 provider 引擎是**编译期硬编码**进 `cli.js` 的，
且上游 0.3.1 把多 provider 引擎整层删了：
- `/MODEL` 选项 = 常量 `MODEL_COMMAND_MODELS`，编译进 bundle，不读任何配置文件；
- 0.3.1 `resolveCurrentSettings` 不再解析 settings 的 `provider.active` /
  `provider.providers` 目录（目录还完整躺在 `.deepcode/settings.json`，成死代码）；
- 旧自定义版（2026-09-01 前）下拉是 DeepSeek + `/SF-MODEL`(SiliconFlow) +
  `/SC-MODEL`(SCNet) 两级菜单，靠选中模型→写 `provider.active`→按 active provider
  的 `apiBase`+`apiKey`（`${VAR}` 展开）建连。
`npm i -g` 覆盖运行入口全局 `cli.js` 为上游默认 → 自定义丢失。演进史/旧清单可从
`C:\deepcode\.deepcode\cli\cli.js.bak-*` 反查。

**修复路径**：
1. 确认运行入口：`which deepcode`（npm shim）→ 指向的那个 cli.js 才生效；
   特征串 `grep -c MODEL_COMMAND_MODELS cli.js` 佐证是不是同一个产物。
2. 对比 `.bak` 反查被删功能的行为与模型清单。
3. 打补丁到**生效的编译产物**（或改源码重建；本机做法=直接改 cli.js，已留备份）：
   - 读侧 `resolveSettingsSources`：解析 `provider.active` → providers 目录取 active
     配置，apiKey 做 `${ENV}` 展开（值放 `~/.deepcode/settings.json` 的 `env`），
     按 active provider 覆盖 `baseURL/apiKey`，返回带 `provider`；
   - 写侧 `applyModelConfigSelection`：持久化 `provider.active`（并入 changed 判定）；
   - 下拉：DeepSeek + SF/SC 两段式，选中子模型 `selection.provider` 带
     `siliconflow`/`scnet`，顶层 DeepSeek 带 `deepseek`。
4. 验证：改完 `node --check cli.js`（ESM 用同目录 `.js` 临时文件避开扩展名问题）；
   `deepcode -x -p "…"` headless 冒烟；`/MODEL` 菜单需人工在 TUI 里点验。
5. 留**重打脚本**（升级覆盖后重打）：`C:\deepcode\.deepcode\cli\.mr\patch.cjs
   <cli.js路径>`（含 new_*.txt 片段，断言唯一命中、先 --check 再落盘）。
**案例**：2026-09-06，/MODEL 多 provider 还原（备份 `cli.js.bak-20260906-075745-modelrestore`）。

### 模式 8：Cerebellum/预热点钩子同步阻塞 → 每会话首轮/每次压缩卡 ~120s

**症状**：会话"首轮等 ~120s 才见模型"或"自动压缩时卡 ~120s"；单次模型调用其实仅 ~1s。

**根因**：`.deepcode/hooks.json` / `.deepcode/settings.json` 把 cerebellum/预热写成**同步命令**
（`python3 …cerebellum-scheduler/scheduler.py session_start / pre_compact`、
`token_saver_mcp_server.py --cli prewarm`），`timeout 120`；Session 在发首个模型前 /
压缩前同步等它（scheduler 内部 ollama/DB/网络超时累计），白卡整轮。

**定位**：PERF 二分打点（skills_ready → `_execute_turn` hooks 块一步 ~120s）+
`discover_hooks`/grep 打印钩子命令与 `timeout`，一眼看到同步 `timeout 120` 的 cerebellum。

**修复**：改**分离式** `cmd /c start "" /b python3 …`（timeout 5–10），路径顺带
`C:/DEEPCODE`→`C:/deepcode`。cerebellum/预热照常在后台跑，不再卡会话。
实测：py harness 首轮 ~126s→**7.8s**；DeepCode CLI `.deepcode/settings.json` 两处
PreCompact 同步 120 同改；PreToolUse 沙箱校验（timeout 15）语义上必须拦在工具前，**保持同步**。

**防回潮自检**：`grep -n '"timeout": 1[0-9][0-9]' .deepcode/settings.json .deepcode/hooks.json`
应无输出；cerebellum/prewarm 类钩子一律用 `start "" /b` 分离式（参照 SessionEnd 那批）。
**案例**：2026-09-06。

### 模式 9：/MODEL 切了模型仍发旧/默认模型 → env 覆盖或路由没生效（如 scnet 422）

**症状**：/model 选 scnet/SF 组的 DeepSeek-V4-Flash 后，请求仍报
`HTTP 422 Model Not Exist: deepseek-v4-flash`；把 settings 顶层 model 改成大写
`DeepSeek-V4-Flash` 甚至 `GLM-5.2` 也不变（仍发小写 deepseek-v4-flash）。

**根因**（2026-09-06 debug 实测）：**环境里导出 `DEEPCODE_MODEL=deepseek-v4-flash` 被
CLI 当 `MODEL`、以最高优先级覆盖 /model 选择**。resolve 实测 `envMODEL` 恒压过
`projModel` → 永远发小写 deepseek-v4-flash，而 scnet 只认大写 → 422。
（`/MODEL` 补丁另见模式 7：功能来自编译产物、升级会被上游覆盖。）

**定位**：① `env | grep -iE 'MODEL'`；② 在 `cli.js` 的
`resolveSettingsSources` model 行后临时注入 `console.error("[resolve] envMODEL=%s projModel=%s …")`
（实测即现形，改完记得删）。

**修复**：把 cli.js 里 model 解析行**重排为 settings.model(project/user，=/model 显式) >
env(MODEL/DEEPCODE_MODEL) > 默认**，改完 `node --check`。scnet/SF 需配好各自的大写
model id 与 apiBase/apiKey。验证：scnet `DeepSeek-V4-Flash` 通、deepseek 默认通；备份
`cli.js.dbg-bak`（含 bug 旧版）。

**防回潮**：新增 env 覆盖前先查 resolve 优先级；shell 别长期挂 `DEEPCODE_MODEL`（会静默锁模型）。
**案例**：2026-09-06。
### 模式 10：上游升级覆盖 /MODEL 多 provider → 按 patch 清单重建

**症状**：`npm i -g @vegamo/deepcode-cli` 升级后，`/MODEL` 下拉只剩 DeepSeek 三个
默认模型，SiliconFlow / SCNET 两级菜单消失，多 provider 切换失效。

**根因**：DEEPCODE 的 /MODEL 多 provider 实现（SF_MODELS/SC_MODELS 数组、
provider 子步骤、providerCatalog 自动检测）全部编译进 `cli.js`，不在上游源码中。
`npm i -g` 覆盖全局 `cli.js` → 自定义全部丢失。

**重建清单（严格按序执行）**：

1. **确认生效入口**：
   ```bash
   which deepcode  # 确认指向的 cli.js 路径
   grep -c "/SF-MODEL" "$(dirname $(which deepcode))/../lib/node_modules/@vegamo/deepcode-cli/dist/cli.js"
   # 预期结果 0 → 需重建；>0 → 已是最新 DEEPCODE 版
   ```

2. **对比 patch 文件**：
   - 打开 `C:\deepcode\.deepcode\cli\patches\model-multi-provider-patch.js`
   - 对照当前 cli.js 找差异（grep 关键标识符 `/SF-MODEL`、`SF_MODEL_ENTRY`、`SC_MODELS`）

3. **打补丁到编译产物**（本机直接改 cli.js，留 .bak）：
   - **读侧** `resolveSettingsSources`：解析 `provider.active` → 取 providers 目录
     active 配置，apiKey 做 `${ENV}` 展开，按 active provider 覆盖 `baseURL/apiKey`
   - **写侧** `applyModelConfigSelection`：持久化 `provider.active`（并入 changed 判定）
   - **下拉菜单**：DeepSeek + SF/SC 两段式，选中子模型 `selection.provider` 带
     `siliconflow`/`scnet`，顶层 DeepSeek 带 `deepseek`
   - **模型清单**：`SF_MODEL_ENTRY`/`SC_MODEL_ENTRY` 触发子菜单，`SF_MODELS`/`SC_MODELS`
     定义各自模型列表，`MODEL_COMMAND_MODELS` 保持上游三个（DeepSeek 原生）
   - **键盘导航**：optionCount 包含 sf/sc 子步骤长度，左箭头从子步骤返回主菜单

4. **语法验证**：
   ```bash
   node --check cli.js  # ESM 用同目录 .js 临时文件避开扩展名问题
   ```

5. **功能验证**：
   ```bash
   deepcode --version  # 确认版本号
   grep "/SF-MODEL" cli.js  # 确认 DEEPCODE 特征标记存在
   deepcode -x -p "hello"  # headless 冒烟
   # /MODEL 菜单需人工在 TUI 里点验：DeepSeek 三个 + SF/SC 入口 + 子菜单模型列表
   ```

6. **留备份 + 重打脚本**：
   ```bash
   cp cli.js "cli.js.bak-$(date +%Y%m%d-%H%M%S)-modelrestore"
   # 重打脚本：C:\deepcode\.deepcode\cli\.mr\patch.cjs <cli.js路径>
   ```

**按源码重建（推荐，比直接改产物更可维护）**：
1. `cd <deepcode-cli 源码>/packages/cli`
2. 修改 `src/ui/components/ModelsDropdown/index.tsx`（对照 patch 文件 Section 1-6）
3. 修改 `src/ui/views/PromptInput.tsx`（透传 pendingProvider）
4. 修改 `src/ui/views/App.tsx`（handleModelConfigChange 处理 provider）
5. `cd <deepcode-cli 源码>`，修改 `packages/core/src/settings.ts`（applyModelConfigSelection 加 provider catalog）
6. `npm run build`
7. 复制 `dist/cli.js` 到全局安装路径
8. 按第 4-5 步验证

**防回潮**：每次 `npm i -g` 升级后，先跑 `grep "/SF-MODEL" cli.js` 检查特征标记，
若缺失则立即按本清单重建。

**案例**：2026-09-06，/MODEL 多 provider 还原 + patch 文件沉淀。

### 模式 11：移植代码"顺手优化"状态语义 → 回收/枯败分支静默失效

**症状**：移植 Hermes/上游状态机代码后，正向路径（prepare→commit→claim→done）全部
跑通，但**回收/枯败分支永远不触发**：超时租约不被收回、死单堆积，统计里
`stale_leasable` 只增不减。

**根因**：移植 `claim_delivery` 时把 Hermes 语义"只设租约、status 保持 pending"
改成了"顺手续上 sent"。而 `reclaim_stale` 的 `WHERE status='pending'` 扫不到
已推进到 sent 的条目 → 租约过期判据形同虚设。根子不在 SQL，在**状态字段语义漂移**：
写路径改了 status，读路径还按原语义扫，两端口径不一致。

**修复**：严格按 pattern 原语义回退：
- `claim_delivery()` 不改 status，只设 `lease_owner/lease_expires_at/attempts+1`，
  返回 `CLAIM_*` 五态（claimed/busy/exhausted/not_pending/missing）；
- `reclaim_stale()` 扫 `pending`，用 `_parse_iso` 把 `lease_expires_at` 与 now 做
  datetime 比较判定 `lease_held`，超限 attempts 置 dropped；
- `mark_dropped()` 覆盖 pending/sent 两态。

**防回潮**：移植含状态机的代码时，逐条核对写路径改了哪些列、读路径的
`WHERE status=?` 是否闭环；专门为**回收/超时/丢弃分支**补一条回归测试——
正向路径通过不能证明状态机闭环。

**案例**：2026-09-10，Hermes 5 模式集成 outbox.py（claim_delivery/reclaim_stale 死单）。

---

### 模式 12：PR CI 全红（invalid-syntax + 所有 test job 收集期失败）→ 多行短引号 f-string + 本地工具版本漂移

**症状**：推到上游的 PR，lint job 报一串 `invalid-syntax`；同时 test(3.12/3.13/3.14) **全挂**，
且失败发生在导入/收集期（不是断言失败）。本地拿最新 ruff 跑同一文件却是**另一批**"错误"
（I001/UP035/BLE001…），越"修"越多。

**根因（两层，都要认清）**：
1. `text=f"🚫 Command BLOCKED: {command}` 换行 `Reason: {blocked_reason}"` —— **短引号
   （非三引号）字符串里不能有裸换行**。这是词法层错误，**任何 Python 版本都非法**，与
   `pyproject.toml` 的 `target-version` 无关（别被 "py312" 误导成版本兼容问题）。
   本 PR 里批量路径写的是两条独立 `results.append`，所以只有单命令路径炸 —— 同一文件里
   两种写法并存，正是漏网的来源。
2. **本地 ruff 版本 ≠ CI pin 版本**：CI 用 `ruff-pre-commit` 的 rev（如 v0.15.21，默认规则集
   E4/E7/E9/F）；本地 `pip` 装的 ruff 0.16.x 默认规则集更宽。用本地 ruff 复现，会对
   **连 main 上的同一文件**都报 23 个错（而 main 的 CI 是绿的）→ 差点去修 23 个不存在的错误。

**定位（必须按 CI 复刻工具版本）**：
```bash
# 1) 先看 CI 到底 pin 了哪个版本
grep -n -A3 "ruff-pre-commit" .pre-commit-config.yaml
# 2) 装同版本（用临时 venv，别动全局）
python -m venv "$TMP/rv" && "$TMP/rv/Scripts/pip" install -q "ruff==<该 rev 的版本>"
"$TMP/rv/Scripts/ruff" check <file>            # 期望：All checks passed
"$TMP/rv/Scripts/ruff" format --check <file>   # 语法错时这里直接 parse 失败
# 3) 判定"是不是本 PR 引入的"：把 main 版本喂给同一个 ruff 比对
git show <main-sha>:<file> | ruff check --stdin-filename <file> -
```

**修复**：改成单行 + `\n` 转义（渲染不变），**并补尾逗号** —— exploded 的函数调用缺尾逗号时
`ruff-format` 仍会红。本次为 `+1/-2` 的一行改动。

**防回潮**：
- 长中文/emoji 消息要换行就写 `\n` 转义或用三引号，别把真换行写进短引号字面量；
- 提交前跑 **CI 同版本** ruff 的 `check` **和** `format --check` 两条，别只跑本地最新 ruff；
- `py_compile` 只证明"能编译"，跨行 f-string 这类会在 import 期炸，**一次拖垮全部 test job**；
- 本地全绿 ≠ CI 绿，CI 绿才算绿（本仓铁律：落地在前、PR 在后，但"验证"要对齐 CI 的 pin）。

**案例**：2026-09-12，HKUDS/DeepCode PR #228（`tools/command_executor.py`），push `a9b2fc6f` 后 15/15 checks success。

### 模式 13：凭据轮换/路径漂移 → 脚本静默失效（token 散落多处 + 硬编码 + `F:\` 死路径）

**症状**：换 token 后「有的工具好、有的 401」；PR 监控/自动化脚本**不再产出更新，却不报错**
（静默降级）；老脚本里还写着 `F:\DEEPCODE` 这类已废弃路径。

**根因**：同一份凭据散落 6+ 落点（`.env` / `settings.json` / `.mcp.json` / `.git/config` /
脚本硬编码 / 用户环境变量 / bash 启动文件），没有单一真相源；脚本还把 token 写成字面量，换
token 时必然漏改。**第二层**：脚本读的**变量名**和 `.env` 的键名不一致（`GITHUB_TOKEN` vs
`GITHUB_PERSONAL_ACCESS_TOKEN`）→ 不报错，直接匿名调用（60 次/小时），看起来「只是慢」。
**第三层**：记录落点的文档本身会过期（写「均已生效」，实测 `~/.bashrc`、`setx`、
`~/.deepcode/settings.json`、`gh hosts.yml` 早就没有该变量）→ 别继承过期文档去排查。

**修复**：① 明确唯一真相源 = 项目 `.env`；② 让脚本**运行时解析**凭据（`GITHUB_TOKEN` >
环境变量 > 项目 `.env`），脚本里不再出现字面量；③ 换 token 后 `grep -rIl` 全仓扫旧值；
④ 把落点清单按**实测**重写成「生效中 / 已失效」两段。

**防回潮**：
- 扫残留的全树命令（Windows/git-bash）：
  `grep -rIl --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=.venv "$OLD" C:/deepcode C:/dc-*`
- **`grep | timeout` 的 0 命中是假阴性**：管道输出块缓冲，被 `timeout` 杀掉会丢掉全部结果并显示 0；
  要么给足时间，要么重定向到文件再判。
- 别用 `Path.rglob("*")` 扫 `C:\deepcode`（深挖 node_modules/.venv，10 分钟跑不完）；
  `grep -rIl --exclude-dir=…` 或 `os.walk` + 遍历时剪枝。
- 会话日志 `~/.deepcode/projects/**/*.jsonl` 会留档聊天里贴过的 token —— **扫不到 ≠ 没泄漏**。

**案例**：2026-09-12，用户换 GitHub token：`.env`/`settings.json`/`.mcp.json`/`.git/config`/
`.deepcode/rules/github-token.md` 统一新值（记 sha256[:16] 指纹）；`scripts/start_pr_watch.vbs`
去硬编码 + `F:\DEEPCODE`→`C:\deepcode`；`scripts/pr_watch.py` 加 `.env` 兜底解析；
6 处旧值历史副本（.bak / backups / `targets/*.py`）抹成占位符；实测 `rate_limit 5000/5000`。

### 模式 14：本地大包 WIP → 拆成可提 PR（先核三件事，再动手）

**症状**：主工作区堆着大批未提交改动（本例 20 tracked 文件 +2178/-63，另加 274 个未跟踪），
「看着都能提 PR」，一提就红、或被维护者以「太大/方向不对」关掉。

**动手前的三个硬核对**（任一不过就先别提）：

1. **新增 import 的落点是否在未跟踪层** —— 把 diff 里每个新 `import` 的落点查出来。
   本例 3 个（`core/harness/env_sanitize.py`、`core/harness/redaction.py`、
   `core/providers/egress.py`）全是**未跟踪**的本地模块 → 只提跟踪文件的 diff 就是
   运行期 ImportError，CI 必红。
2. **两个 `--stat` 数字是否一致** —— `git diff --stat`（工作区 vs HEAD）≠
   `git diff upstream/main --stat`（工作区 vs 上游）说明这个文件还夹着**早先本地提交**的改动，
   必须逐 hunk 挑。本例 `core/agent_setup.py`：WIP 只有 +14（姿态日志），相对上游却是 29 行；
   多出的 4 处无关改动里包含**删掉公开参数 `provider_cleanup`** 的破坏性变更 → 整文件提交就夹带进去了。
   同时确认要带上的 hunk 自成一体（本例姿态日志依赖 `logger`，上游第 24 行
   `from loguru import logger` 已有，无需自己加）。
3. **与现有 open PR 去重** —— 拉全部 open PR 的 `pulls/{n}/files` 对照文件清单。
   本例 24 个 open PR 各自占位：#229 已覆盖 A 块（`command_guard.py`+`tools/shell.py`）、
   #211/#208 占着 config/registry → **只剩 C 块零重叠**，提它才不撞车。

规模自检：单 PR 目标 <400 行、单主题。上游对 bundle 的既定反应是关
（本仓 #181「too big, asked split」、#200「P1+P2+P3 bundle wrong direction」）。

**起步方式**：`git worktree add -b <branch> /c/dc-<name> upstream/main` 拉干净基线，
再**手工挑 hunk**（不要整文件 checkout），这样天然不会带上本地历史提交。

**踩坑**：

- **CI 只在 PR 存在时才跑** —— 本仓所有 workflow 都是 `push: branches:[main]` +
  `pull_request: branches:[main]`，推特性分支到 fork **零触发**（`/commits/{sha}/check-runs`
  返回 0/0，白等 8 分钟）。要验 CI 就得先开 PR；开 PR 前只能在本地用 **CI pin 的工具版本**
  自证（本例 `ruff==0.15.21`，见 `.pre-commit-config.yaml`，装进临时 venv）。
- 纯新增 helper 单提会被质疑「死代码」——把**调用方**一起纳入 PR 才成立（本例调用方是
  `core/agent_setup.py` 的会话建立日志 + `workflows/code_implementation_workflow.py`）。
- 提 PR 前先 `git log --oneline upstream/main..HEAD` 自查 commit 数/主题，别把本地几十个提交带进去。

**案例**：2026-09-12 从主工作区安全强化大包里拆出「默认权限姿态」= PR #231
（3 commit / 4 文件 / +114-1），CI 同版 ruff 双清 + 75 passed，开 PR 后 15/15 success、
mergeable_state=clean。

### 模式 15：shell 默认值是 POSIX 根路径 → Windows 上 spawn 前即失败（bash 工具"全挂"）

**症状**：本机所有 bash 调用失败，但**不是卡死**——命令根本没被 spawn。
sandbox on → `exit_code=127`（`deepcode-windows-sandbox: failed to start`）；
sandbox off → `FileNotFoundError [WinError 2]`。上层工具（`run_steps`）表现为
"每一步都失败"，极易误判成上层逻辑的 bug。

**根因**：`core/harness/sandbox.py` 把 `shell` 默认值写死为 **POSIX 根路径**
`/bin/bash`。原生 Windows Python 不认 MSYS mount，`/bin/bash` 被当成
`C:\bin\bash`（不存在）→ spawn 之前就失败。反证：同仓
`core/harness/hooks/execution.py` 早已按 `os.name` 分支（`COMSPEC`/cmd.exe），
说明平台差异被考虑过，只是这个默认值漏了。

**判别（5 秒）**：字面量 vs 探测结果对比 spawn。
`shutil.which("bash")` 有值 **≠** `/bin/bash` 可用；判据是 `Path(shell).is_file()`。

**修复**：`default_shell()` = `DEEPCODE_SHELL` 覆盖 > POSIX 保持 `/bin/bash` >
Windows `shutil.which("bash")`/`("sh")` > 兜底仍返回 `/bin/bash`（**不静默换成
cmd.exe**：换 shell 语言会产出另一种语法的错，比"路径不存在"更难查）。
`lru_cache` 缓存探测；显式传入的 `shell=` 永不改写；`build_exec_command` 一处
解析，sandbox on/off 共用同一解释器。

**教训（本模式的核心）**：旧测试断言 `argv == ["/bin/bash", "-c", ...]`，等于把
这个 bug **钉死**；纯 argv 结构断言对"路径不存在"完全无感。凡是"默认值 = 平台
绝对路径/外部可执行文件"，必须三件套：**可 env 覆盖 + 启动探测存在性 + 真 spawn
的回归测试**。

**相邻陷阱**：`BashTool` 用**纯字符串** `"Error: ..."` 表达"策略拒绝"，正常结果
才用 `ToolResult.is_error`。按类型判定的调用方会把**被拦截读成成功**并继续执行
——`run_steps` 现显式识别 `Error:` 前缀归到 `refused`。

**案例**：2026-09-13，`core/harness/sandbox.py` `default_shell()` +
`core/harness/__init__.py` 导出 + `tests/test_harness_sandbox.py` 10 个新测试
（含 sandbox off / job on 两条真 spawn）。实机：bash 与 `run_steps` 双双 rc=0。

### 模式 16：bash 工具里用 `&` 后台化 → `'close'` 永不触发 → 工具调用与会话**永久卡死**

**症状**：会话日志（`~/.deepcode/projects/<slug>/<sid>.jsonl`）最后一条是 bash 工具**调用**、
**没有对应结果**，此后该会话再无任何写入（TUI 永久转圈，用户描述为「死机/要硬开机」）。
机器本身**未必冻死**：同期其它长跑任务可能还在写文件（本例被后台化的 pytest 一直写到
01:05 才卡在 `tests/test_tui.py`）——那是**症状残留**，不代表会话还活着。

**根因**（2026-09-14 复现确认）：`bash-handler.ts` 的 `executeShellCommand` **只在
`child.on("close")` 里 resolve**。命令里用 `&`（如
`cd X && nohup sh run.sh >/dev/null 2>&1 & sleep 25; echo ...`，注意 `&` 会把**整个
`A && B && C` 列表**后台化）时，后台子 shell **继承本次工具调用的 stdout/stderr 管道**
并在外层 shell 退出后继续持有 → Node 的 `'close'`（须等 stdio 结束）**永不触发**；
而超时分支 `triggerTimeout` 只调 `killProcessTree(pid)`（win32 = `taskkill /PID <pid> /T /F`），
此时 shell 的 pid **早已退出 → taskkill 返回 128 空操作**，且它自己也不 resolve。
两条路都断 ⇒ Promise 永不 settle ⇒ 工具调用永不返回 ⇒ **会话永久卡死**（且会一直占着
TUI，用户只能硬关机）。

**判别（30 秒）**：`'exit'` 触发 ≠ `'close'` 触发。看命令是否含 `&`/`nohup` + 会话日志
是否停在 tool_call 无 result。独立复现脚本/补丁脚本已留在
`C:\deepcode\.deepcode\cli\.bash-wedge\`。反证：去掉 `&` 或改用 `run_in_background: true` 立即恢复。

**修复（两层兜底 + 防重复，源码与生效产物均已落地）**：
1. `triggerTimeout`：kill 之后再挂 2s 兜底 `forceSettle(null)`（**不依赖任何事件**）；
2. 新增 `child.on("exit")` → 2s 后 `forceSettle({code,signal})`（shell 已退出、
   管道被后台进程占住时也能结算）；
3. `close` 处理加 `if (settled) { return; }` 防重复 settle；
4. **超时已触发时不得被 exit 覆盖**：`exitCode: timedOut ? null : childExit?.code`，
   否则被 kill 的超时命令会被报成 `ok: true` 假成功；
5. 结算时 `child.stdout?.destroy(); child.stderr?.destroy();` 并追加提示文案
   （HELD_PIPE_NOTE），教会模型改用 `run_in_background: true`。

**落地产物（关键，别只改源码）**：
- 源码 `deepcode-cli-source/packages/core/src/tools/bash-handler.ts` +
  回归测试 `src/tests/tool-handlers.test.ts`（"Bash settles when a background descendant
  keeps the output pipe open"，用 `bashMinTimeoutMs: 1` 把兜底压到可测）；
- 生效产物 = 全局 `@vegamo/deepcode-cli/cli.js`，用**可重打脚本**
  `node C:\deepcode\.deepcode\cli\.bash-wedge\patch-bash-wedge.cjs <cli.js>`
  （断言唯一命中 → 写 `.patched` → `node --check`（ESM 需同目录 `.mjs`）→ 覆盖；
  先备份 `cli.js.bak-<ts>-bashwedge`）。

**验证（端到端）**：`deepcode -x -p '... sleep 5 & echo hi ...'` 实测工具结果返回
`ok:true` + 提示文案（**≈2s 结算**，而非等 600s 超时）；会话 jsonl 里出现 tool result。
判定标准是**会话日志出现结果**，不是「模型回了一句 DONE」（模型可能绕开该命令）。

**防回潮**：① 长任务一律 `run_in_background: true`，**不要在命令里用 `&`**；
② `npm i -g` 升级覆盖 cli.js 后重跑 patch 脚本（同模式 7/10 的产物覆盖坑）；
③ 通用原则：**任何「只在某个事件里 resolve」的子进程封装都必须有 timeout / destroy 兜底**
——事件可以永远不来（`'close'` 依赖对端关闭管道，而对端可以是个 detach 的孙子进程）。

**0.4.3 状态（2026-10-07 升级后实测）**：fix1/fix2 **已上游化** —— vanilla 0.4.3 自带 drain deadline + `HELD_PIPE_NOTE`，以及与本补丁逐行同义的 `isUsableCwd` / `getSessionCwd`（脏 cwd 即删）/ `updateSessionCwd`（不可用即删）。⇒ 升级后**不重打** `patch-bash-wedge.cjs`：其锚点是「未修形态」，重跑必然 abort —— **abort 是预期行为**。判据 = 先在 vanilla 里查 `isUsableCwd` / `HELD_PIPE_NOTE` / drain 逻辑的存在性，再决定重打还是跳过。

### 模式 17：Windows ACL 修复在热路径 → 进程创建风暴 → `CreateProcess` 卡死（suite/会话静默焊死）

**症状**：测试套件跑到某个百分比后**再无输出**（本例 2026-09-13 夜里 81 分钟跑到 93%
卡在 `tests/test_tui.py`；同一份代码第二次跑到 43% 卡在 `tests/test_loop_cli.py`），
除 `Ctrl-C` 外没有任何提示；用户侧表现为「死机、要硬开机」。抓栈可见**多个线程同时**
停在 `subprocess.py:_execute_child → _winapi.CreateProcess`（本例：TUI 主线程 +
durable-event relay）。单独跑那个测试文件却可能过（压力不够）。

**根因**（2026-09-14 faulthandler 抓栈 + 压测确认）：
1. `core/private_storage.py:_run_icacls` 用 `subprocess.run([...], timeout=15)` 起
   `icacls.exe`。**`timeout` 从子进程创建完成才开始计时**，`_winapi.CreateProcess`
   本身没有上界；8 线程压测实测单次创建可卡 >27s 才返回（>15s 的 timeout 形同虚设）。
2. `core/persistence/database.py:_harden_files`（每文件 4 个后缀 × 3 条 icacls）在
   **每次 `_connect()` / `read()` / `transaction()`** 都被调用 → 一轮套件几万次进程创建。
   这同时违反本仓自己的契约：`tests/test_private_storage_acl_once.py` 写明
   「ACL 只在**创建时**限制一次，打开已有文件不得重跑 icacls」；且新建的 `-wal/-shm`
   会从已加固的父目录**继承**受限 ACL，本就不需要每次再修。

**判别（1 分钟）**：`python -m pytest <可疑文件> -o faulthandler_timeout=60 -o faulthandler_exit_on_timeout=true`
—— 卡住时 faulthandler dump 全部线程栈并退出；栈里出现 `_winapi.CreateProcess` 即命中本条。
（对比模式 16：那条的卡死是会话 jsonl 上没有 tool result，本条是 **pytest 进度**停住。）

**修复（三层，均已落地并验证）**：
1. **创建不可卡**：`_run_icacls` 把 spawn 放进 daemon worker 线程，`Event.wait(15+5s)`
   超时即**放弃并返回 False**（fail-safe：ACL 保持原样、路径仍可访问），绝不阻塞调用方；
   内层 `timeout` 保留。
2. **移出热路径**：`_harden_files` 按**路径**记忆化，每进程每文件只修一次。⚠️ **别用文件身份
   `(路径, st_ino, st_ctime_ns)` 做键**：WAL 的 `-wal/-shm` 每次连接都被 SQLite 删掉重建，
   身份一直在变 ⇒ 仍会每次 open 重跑 2 次 icacls（实测 10 轮 read+transaction：身份键 80 次
   修复 = 240 个 icacls 进程，路径键只剩 **2 次**）。依据：这些文件创建在**已被限制的父目录**里，
   会继承受限 ACL——`ensure_private_directory` 本来就是这个规矩（只限制自己创建的那一层）。
   （`lstat` 失败即尚不存在，跳过，等它出现再修。）
3. **别再静默焊死**：pytest 配 `faulthandler_timeout=300` + `faulthandler_exit_on_timeout=true`
   （`pyproject.toml` 为提交版；本机 `pytest.ini` 优先生效——注意 `*.ini` 被 .gitignore）。

**回归测试**：`tests/test_private_storage_acl_once.py::test_icacls_is_abandoned_when_the_spawn_itself_blocks`
（monkeypatch `subprocess.run` 永久阻塞 + 把放弃阈值调到 0.2s，断言立即返回 False）；
`tests/persistence/test_database.py::test_an_existing_database_is_not_restricted_again_on_every_open`
（11 次 open 后主库文件只被加固 1 次）。

**验证**：改前 `tests/test_tui.py` 整文件在第 41 个用例永久卡住；改后 **58 passed / 129s**，
路径键版复测 **58 passed / 82s**（还是与后台全量套件并行跑的）；`tests/test_loop_cli.py`
13 passed / 63s（改前该文件在套件里卡死）；`test_private_storage_acl_once.py` +
`test_private_storage_windows.py`（真 icacls，断言危险 ACE 确被移除）+
`tests/persistence/test_database.py` 共 24 passed / 6.7s。

**防回潮**：① 任何「每次 open/read 都做」的安全加固先问一句「是不是只需在创建时做」；
② 任何 `subprocess.run(timeout=…)` 都不能当作「创建也有上界」用（要上界就把 spawn 放进
可放弃的线程/进程）；③ 本地长跑套件一律带 `faulthandler_timeout`，让卡死自己说话、自己退出。

### 模式 18：本机全量测试「一堆失败」→ 先证明是环境还是代码（CI 环境对齐三件套）

**症状**：本机跑套件得到 200+ 失败，看起来像灾难；但同一份代码上游 CI 是绿的。
真实案例（2026-09-14）：`tests` 全量 **232 failed / 1705 passed**，对齐环境后 **83 failed /
1854 passed**——**149 个（64%）是环境假红**，与代码无关。

**判别法（按顺序，成本递增）**：
1. **子进程能否 `import` 本仓**：`cd /tmp && python -c "import core"`。
   CI 是 `pip install -e ".[test]"`（包在 site-packages 里指向仓库），本机常常什么都没装 ⇒
   凡是"起子进程/换 cwd 再 import"的用例全红，报 `ModuleNotFoundError: No module named 'core'`。
   **30 秒证伪**：同一文件跑两遍，第二遍加 `PYTHONPATH=C:/deepcode`——实测
   `test_code_mode.py` **11 failed → 17 passed**。
2. **async 用例有没有插件**：数标记（`grep -rc "pytest.mark.asyncio" tests`，本仓 **140 个/27 文件**），
   再看 `pip list | grep -i pytest`。没有 `pytest-asyncio` 时全部报
   `Failed: async def functions are not natively supported.`（= 用例**静默空转**，绿/红都不代表被测行为）。
   ⚠️ **别只看 `pyproject.toml` 就下结论**：本仓 `pyproject.toml` 只有 `[build-system]` + 工具配置，
   **没有 `[project]` 段**，包元数据在 **`setup.py`**，而它的
   `extras_require["test"] = ["pytest>=8,<10", "pytest-asyncio>=1,<2"]` **一直都在**——CI 的
   `pip install -e ".[test]"` 是有效的，只是**本机没装**（09-14 我因为只查 pyproject 就写下
   "extra 是空操作"，是错的）。查打包元数据：`setup.py` / `setup.cfg` / `pyproject.toml` 三处都要看。
   本机验证：`pip install --target <tmp> pytest-asyncio --no-deps` + `PYTHONPATH` 指过去，不动全局。
3. **`import X` 绑到哪个文件，必须在 pytest 会话里问**：
   本机 `python -c "import deepcode; print(deepcode.__file__)"` 得到 `C:\deepcode\deepcode.py`
   （`python -c` 的 sys.path[0] 是 cwd），**但 pytest 会话里是 `C:\deepcode\__init__.py`**（没有 `main`）
   ⇒ 6 个用例 `AttributeError: module 'deepcode' has no attribute 'main'`。机制：pytest 默认
   `--import-mode=prepend` + `tests/__init__.py` + **仓库根 `__init__.py`（tracked）** 让 pytest
   一路向上找"包根"，最后把**盘根 `C:\`** 插进 `sys.path[0]`，于是 `import deepcode` 命中
   **"仓库根目录本身"这个包**；而 `setup.py` 的 `console_scripts: deepcode=deepcode:main` 要的
   `main` 在 `deepcode.py` 里，不在 `__init__.py` 里。Linux CI 的 checkout 目录名是 `DeepCode`
   （大写），大小写敏感的文件系统上 `deepcode` 不匹配它 ⇒ 侥幸走 `deepcode.py`，**上游永远看不到**。
   **教训：判别法必须和失败处在同一环境**——在 pytest 里打印 `deepcode.__file__` / `__spec__.origin`；
   只在 shell 里 import、只看 `git check-ignore`，都会骗你（我 09-14 就因此误判成"未跟踪的
   `deepcode/` 残留目录遮蔽"，把目录改名后那 6 个用例**照样红**）。
   **修法（已落地 2026-09-14，提交 `8a19b950`）**：删掉仓库根那个 tracked 的 `__init__.py`，
   并同步删掉 `MANIFEST.in` 的 `include __init__.py`（pre-commit 的 check-manifest 要求两边一致；
   CI 打包 job 的 `scripts/verify_python_distribution.py` 不引用它）。删后 `import deepcode` →
   `deepcode.py`，`tests/test_cli_logging_bootstrap.py` + `tests/test_version_metadata.py`
   **6 failed → 7 passed**。**别选"在 `__init__.py` 里 re-export `main`"**：`test_cli_logging_bootstrap.py`
   会 monkeypatch `deepcode._bootstrap_logging`，包绑定下这个 patch 打不到 `deepcode.py` 的模块全局（语义断裂）。

**收尾**：把「CI 怎么跑」抄成一条本地命令再读结果，否则你读到的是环境噪音；
报告失败时必须给出**分类**（环境假红 N 个 / 真失败 M 个）和判别依据，不能只丢一个数字。
环境类的假红要**落到仓库里修掉**（能修的部分：删根 `__init__.py`、补 `[test]` 依赖声明），
别只在报告里写一句"本机环境问题"——换台机器、重新 clone 一次，原样复发。

### 模式 19：组件自动记忆「静默全丢」→ 三重独立故障叠加，全链路零报错

**症状**：小脑/记忆库长期没有新条目；用户按"小脑没记忆 / 失忆 / 不沉淀"描述。**没有任何报错**——
钩子退出码 0、宿主日志干净、`cerebellum.db` 只是"不再增长"。最容易误判成"模型不行"或"配置没配"。

**根因**：三条**互相独立**的故障同时成立，任一条都足以让生命周期钩子失效，且**全部都静默**：

1. **解压依赖缺失**：`dsh_cerebellum_bridge.py` 解压会话文件优先 `import zstandard`、回退 `zstd` CLI。
   而钩子指定的解释器（`C:\Users\<u>\AppData\Local\Python\pythoncore-3.14-64\python.exe`）**两者都没有**
   → `decompress_zstd()` 走完两条退路返回 `""` → `handle_stop` 打印"无对话内容可提取"后 **`exit 0`**
   （设计成非阻塞，绝不拖垮宿主会话）⇒ **故障完全不可见**。
2. **会话文件名版本漂移**：宿主会话文件已改名 `session.jsonl.zstd` → **`session.v3.jsonl.zstd`**（另有 v2）。
   `locate_transcript` 仍只 `rglob("session.jsonl.zstd")`，活跃工作区 **0 命中** → 掉进"取最新"兜底
   → **抓到跨工作区的无关旧会话**（实测返回 9-04 另一个 workspace 的文件）。
   ⚠️ 即使修好 #1，也只会把**别人的旧会话**反复写进库——比"没有记忆"更坏。
3. **钩子指向废弃副本**：`~/.dsh/hooks/cerebellum-hooks.json` 两条命令写死 `C:/DS-HARNESS/.dsh/...`，
   而活仓库是 `C:/deepcode/deepseek-harness`（前者 `dsh-web-server.log` 停在 09-06、**0 字节**）
   ⇒ 钩子从未在活副本上执行，`C:\DS-HARNESS\.dsh\...\cerebellum.db` 自 09-09 起再没动过。

**定位**（三步，都不需要读源码）：
1. **用钩子配置里的原样命令**手工喂真实 payload 跑一遍，看 stderr——这一步就能同时暴露 #1 和 #2。
2. 单独调 `locate_transcript({session_id: <真实 id>})`，看返回路径是不是**那个会话**。
3. 列出所有副本的 `data/*.db` **mtime 梯度**：哪个在动、哪个停在哪天 ⇒ 停更的那个就是 #3。

**修复**：
- 给钩子解释器装 `zstandard`（或装 `zstd` CLI）。
- `SESSION_FILE_NAMES = ("session.v3.jsonl.zstd", "session.v2.jsonl.zstd", "session.jsonl.zstd", "session.jsonl")`；
  `session_id` 改为**按目录名精确匹配**（`d.parent.name == sid`），次选"文件名/路径含 sid"，最后才兜底取最新。
- 钩子路径改指活副本（本例 `C:/deepcode/.dsh/...`）。

**防回潮自检**：
```bash
# ① 会话文件名是否又变版本
ls ~/.dsh/sessions/*/*/ 2>/dev/null | grep -o 'session[^ ]*jsonl[^ ]*' | sort -u
# ② 各副本 DB mtime 是否都新鲜（有副本停更 = 指向它的钩子在死）
ls -la <每份副本>/data/cerebellum.db
# ③ 端到端：用原样钩子命令 + 真实 payload 跑一次，stderr 必须出现"会话摘要已持久化"
```

**案例**：2026-09-14。

---

### 模式 20：生命周期钩子超时 → 「每次全量重做」的工作必须增量

**症状**：`SessionStart` 钩子稳定耗时 **5m21s**，撞穿 bridge 内置 180s 与钩子配置 120s **两层超时**；
表现为"会话开始要等很久"或"钩子莫名失败"。注意与**模式 8 不同**：模式 8 是"指令写成同步"，
改分离式 `start "" /b` 即可；本模式是**工作本身太慢**，改分离式只会把卡顿挪到后台常驻。

**根因**：`cerebellum_core.index_vault()` 对 vault 的**每个分块无条件调用一次 `ollama_embed`**，
且**每次 `session_start` 都全量重跑**（无任何缓存/增量）。实测 vault 55 篇 → **656 分块 × 0.492s ≈ 323s**
——与观测到的 5m21s 对得上。

**定位**：把钩子的几步（`settings_snapshot` / `index_vault` / `session_briefing`）**分别计时**，
再数分块数与单次 embed 耗时相乘对账。`656 × 0.49 ≈ 323s` 一算即中，比逐行读代码快得多。

**修复**：`index_vault` 加**增量**——先
`SELECT source_key, content FROM semantic_entries WHERE source='note'` 建 map，
`full_text` 与库中内容**逐字相等**即 `skipped += 1; continue`（省掉一次 embedding 调用）；
顺带删掉 `_seen_keys` 之外的历史键（笔记删/缩短后留下的陈旧分块会一直参与检索）。
实测 **323s → 0.1s**（656 个分块全命中跳过）。返回值补 `skipped_unchanged` 便于观测。

**防回潮自检**：`session_start` 端到端应 < 5s；`index_vault()` 连跑两次，第二次 `indexed_notes` 应为 0。

**案例**：2026-09-14。

---

### 模式 21：配置里写死的绝对路径在仓库重构后失效 → 插件树整棵崩、服务根本起不来

**症状**：宿主**完全起不来**——端口无 LISTENING、探活 `000`。日志（`dsh-web-server.log`）里是：

```
Error: dsh: plugin tree failed to load: failed to apply loader entry include (cordis:include):
failed to apply loader entry subagent-deepcode (@deepseek-ai/dsh-subagent-deepcode):
subagent-deepcode: config repoRoot is not an accessible directory: C:/DEEPCODE/DeepCode
```

⚠️ **不是单个工具失效，而是整棵 plugin tree 加载失败**——一个 provider 的路径错，整个 server 起不来。

**根因**：base bundle (`packages/bundle/base/cordis.patch.yml`) 把 `repoRoot` 写死为
`!!js (process.env.DEEPCODE_ROOT || 'C:/DEEPCODE') + '/DeepCode'`，而该仓库当天被**展平**
（provider 实际执行的 `<repoRoot>/cli/exec_cli.py` 已从 `C:\deepcode\DeepCode\cli\` 移到 `C:\deepcode\cli\`）。
注意 `+ '/DeepCode'` 是**硬拼**的 ⇒ 只改 `DEEPCODE_ROOT` 也绕不过去。

**定位**：报错已直接给出路径；关键是**先搞清 provider 到底要什么文件**——读它的 `lib/index.js`
找到实际 exec 的文件名（本例 `<repoRoot>/cli/exec_cli.py`），然后**全盘 find 一次**该文件名，
落到哪就填哪。比对着报错路径猜"该改成什么"可靠得多。

**修复**：**在用户 profile 里用顶层同 id 覆盖**（cordis patch 既有的 override 写法，与 `storage-domain` 一致），
**不动上游 bundle**——改上游会在 DSH 升级时被覆盖或产生冲突。

```yaml
# ~/.dsh/profiles/web/cordis.patch.yml  （headless profile 同样要加）
- id: subagent-deepcode
  name: '@deepseek-ai/dsh-subagent-deepcode'
  config:
    repoRoot: C:/deepcode
    command: 'C:/deepcode/.venv/Scripts/python.exe'
    credentialsFile: 'C:/Users/<user>/.dsh/.credentials.yaml'
    env:
      PYTHONPATH: C:/deepcode
      DEEPSEEK_API_KEY: ''
      DEEPSEEK_BASE_URL: https://token-plan-cn.xiaomimimo.com/v1
```
> 覆盖时要**把 base bundle 的其余字段一并复制**（`command` / `credentialsFile` / 全部 `env`），
> 否则那些字段会丢。改完 YAML 必须校验（含 `!!js` 自定义标签时，PyYAML 要注册
> `tag:yaml.org,2002:js` 的 constructor 才能解析）。

**防回潮自检**：仓库搬过家后 `grep -rn "repoRoot" ~/.dsh/profiles/*/cordis.patch.yml` 复核；
启动后日志里 **`plugin tree failed` 出现 0 次**。

**案例**：2026-09-14。

---

### 模式 22：同一组件多副本分裂（4 份代码 × 4 个 DB）→ 只收敛「废弃副本」

**症状**：配置改了"有的地方生效有的不"；或同一组件在不同宿主下行为不一致；
`grep` 发现同一脚本有 3~4 份、`sha256` 各不相同。

**根因**：组件按**脚本自身位置**解析数据目录（本例 `scheduler.py` 用 `Path(__file__).parent.parent`
推出 project root）⇒ **"脚本放哪就写哪个库"**。本机小脑有 4 份代码 × 4 个 `cerebellum.db`，
而钩子链指向的恰好是**最陈旧那份**（`C:\DS-HARNESS\...`，DB 停在 09-09），MCP 读的却是最新那份
⇒ **写入与读取分裂**，两边各自增长，谁都不知道对方存在。

**定位**：**先判性质，再动手**——哪些副本是"刻意隔离"、哪些是"漂移残留"：
- 本机 `C:\deepcode\.dsh`（DSH 用）与 `C:\deepcode\.deepcode`（CLI 用）**是刻意隔离的，
  两个 DB 必须各自独立、不能合并**（合并会引入 SQLite 锁竞争）。
- `C:\DS-HARNESS\*` 才是废弃残留：判据 = 该仓库的 `dsh-web-server.log` **0 字节且停在 09-06**、
  活进程 pid 指向的是另一个仓库。
对每个副本跑 `Get-Item | Select LinkType,Target`、比 `sha256`、看 `data/*.db` 的 **mtime 梯度**。

**修复**：**只收敛废弃副本**——备份后把
`C:\DS-HARNESS\.dsh\{skills\deepcode-cerebellum, cerebellum-scheduler, mcp-servers, hooks}`
以及 `C:\DS-HARNESS\.deepcode\skills\deepcode-cerebellum` 改成指向 `C:\deepcode\...` 的 **junction**。
这样任何漏网的旧路径引用都自动落到活副本，且**不动刻意隔离的那两份**。

```powershell
# junction 要用 PowerShell 建；cmd mklink 在 git bash 里会被路径转义搞坏
New-Item -ItemType Junction -Path 'C:\DS-HARNESS\.dsh\hooks' -Target 'C:\deepcode\.dsh\hooks'
```
⚠️ **junction 只适用于目录**；单文件副本（如多个 `xxx_bridge.py`）只能用 `cp` 覆盖 + 留 `.bak`。

**防回潮自检**：`Get-Item <路径> | Select LinkType,Target` 应显示 `Junction`；
多份同名脚本 `sha256sum` 应完全一致。

**⚠ canonical 改完的两条落地链路（2026-09-15 加固）**

收敛完副本 ≠ 以后改一处就自动全生效。canonical 只有**一个**编辑点
（`.deepcode/skills/<skill>/`），但活跃宿主各有**物理独立副本**，且两条链路生效时机不同：

| 链路 | 何时读到新代码 | 改完要不要重启 |
|:-----|:---------------|:---------------|
| **钩子**（SessionStart/Stop → bridge → scheduler → `cerebellum_cli.py`） | **每次事件新起一个进程** ⇒ 下次事件即生效 | 不用 |
| **MCP**（`cordis.patch.yml` / `settings.json` → `*_mcp_server.py --mcp`） | **宿主启动时 spawn 一次**，之后常驻 | **必须重启宿主** |

所以「改了没生效」必须**按链路分开判**：钩子已生效、MCP 还是旧的，这种现象是**正常**的，
不是缓存也不是玄学。落地三步：

```bash
# ① 同步（认工具、认方向：canonical = .deepcode，正向推送到 .dsh / ~/.dsh / .claude）
python C:/deepcode/.deepcode/skills/sync-skills-safe.py deepcode-cerebellum
# ② 重启宿主（MCP 链路）——见 dsh-harness-repair Layer 0
# ③ 验证：副本 hash 一致 + 目标副本 tools/list 数量 + 进程启动时间 vs 源码 mtime
```

⚠ **同步前先做破坏性预检**：`sync-skills-safe.py` 会**删掉镜像里 canonical 没有的 `.py`/`.md`**
（`stale_deleted` 计数非 0 就要停下来看删了什么）。先比一次文件清单：

```python
# 镜像独有、会被删的 .py/.md —— 应为空；非空则先确认不是宿主专属文件
mirror_files - canonical_files
```

⚠ 别用 `sync-skill.ps1`：它整目录 `Remove-Item -Recurse -Force`，会连镜像**独立的
`data/cerebellum.db` 一起删**。

**最快的落地判据 = 进程启动时间 vs 源码 mtime**（比读配置、猜缓存都直接）：

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*<组件>*.py*' } |
  Select-Object ProcessId,CreationDate,CommandLine
```
进程 `CreationDate` **早于**源码 `mtime` ⇒ 那个进程跑的是旧代码，必须重启宿主。

⚠ 顺带一坑：`~/.dsh/skills/<skill>/data/*.db` 这类「供 agent 发现技能」的镜像副本，
其 DB 的 mtime 会停在很久以前（本例 09-01）——**它不是活库，永远别让任何 MCP/钩子从那里执行**，
否则读到一个两周前的小脑。DB **mtime 梯度**是判断「哪个副本在死」的最快手段。

**案例**：2026-09-14（副本分裂）；2026-09-15（改完 canonical 后 DSH 侧停留旧代码）。

---

### 模式 23：重启 ollama 留下 `llama-server` 孤儿 → 内存膨胀（Windows 压缩池放大 ~3×）

**症状**：内存使用率莫名高涨（本例用户报 **62%**），但**找不到占内存的程序**——
进程列表里最大的也就 1~2GB，加起来远不够解释差额。

**根因**：两层叠加，第二层才是真正的放大镜：
1. **`llama-server.exe` 是 ollama 的模型运行器子进程，名字里没有 `ollama`。**
   用 `Stop-Process -Name 'ollama','ollama app'` 重启**杀不到它** ⇒ 每重启一次漏一批孤儿，
   模型映射一直不放（实测一架机器积到 4 个，**父进程全部已死**）。
2. **压缩内存放大**：孤儿只占 **2.52GB** 工作集，但杀掉后**释放了 7.42GB**。差额来自
   Windows 的 **Memory Compression** 进程——内存紧张时系统把不活跃页**压缩后留在内存**
   （而非写 pagefile，本例 pagefile 仅 2.12GB），压缩池自己滚到 **8.60GB**；
   孤儿一清，它 5 秒内掉到 **0.19GB**。

**定位**：
```powershell
# 找孤儿：父进程已死的 llama-server
Get-CimInstance Win32_Process -Filter "Name='llama-server.exe'" | ForEach-Object {
  $alive = Get-CimInstance Win32_Process -Filter "ProcessId=$($_.ParentProcessId)" -ErrorAction SilentlyContinue
  if (-not $alive) { "orphan PID=$($_.ProcessId) parent=$($_.ParentProcessId) dead" }
}
# 看放大效应（这个数字才是真凶）
Get-Process -Name 'Memory Compression' | ForEach-Object { $_.WorkingSet64/1GB }
```

**修复**：杀掉全部孤儿（父进程已死 ⇒ 安全）。**正确重启姿势**（以后直接这么写）：
```powershell
Get-Process ollama,'ollama app',llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
# 或整棵树：taskkill /F /T /IM "ollama app.exe"
```
⚠️ **杀 `llama-server` = 把模型从显存里也赶出去**（模型由它持有）。清完必须重新预热，
否则 `ollama ps` 会空无一物，用户会问"**不是说常驻吗**"（见模式 24"资源常驻的证伪"）。

**防回潮自检**：重启后 `@(Get-CimInstance Win32_Process -Filter "Name='llama-server.exe'").Count`
孤儿数应为 0；内存骤降/骤升时**先查 `Memory Compression` 大小**再查进程列表。

**案例**：2026-09-14。

---

### 模式 24：ollama 驻留/上下文两笔账 —— 全局 `KEEP_ALIVE` 覆盖代码意图、`num_ctx` 直换显存

**症状**（两个方向都出现过）：
- 代码/注释写明"按需加载"，`ollama ps` 却显示 `expires_at` 在 **2318 年**（= 永久钉死）。
- 文档承诺"常驻显存"，`ollama ps` 却**空无一物**，用户质问"不是说常驻吗"。

**根因**（两个**独立**机制）：
1. **`OLLAMA_KEEP_ALIVE` 是 Windows 用户级环境变量，会静默覆盖所有模型的默认驻留**——
   任何加载过的模型都永久占显存（本机同时存在 13.79GB 的 gpt-oss 系，一旦加载即爆）。
   代码里**显式传了** `keep_alive` 的调用不受影响，**没传的**（共享 HTTP 层的普通 generate）
   全被改写 ⇒ "代码的意图"与"实际行为"分叉。
2. **`num_ctx` 直接换算成 KV cache 显存**。不显式指定就跟随 Ollama 版本/环境默认值，会**静默漂移**。

**定位**：读**活进程**的 env（不是 registry）；`ollama ps` 看 `expires_at`（`2318` = 永久）
与 `context_length`；改 env 后**必须重启 ollama** 才生效，且重启后**要复验**。

**修复**：
- 删掉全局 `OLLAMA_KEEP_ALIVE`，改由**调用方显式传** `keep_alive`（在共享 HTTP 层加**可选透传参数**，
  置于形参末尾 + 默认 None ⇒ 不影响既有调用方）。分档：EMBED `-1` 常驻 / LLM `30m` / 其他回落默认 5m。
- 显式钉 `num_ctx`。**实测 qwen3:14b 的 KV 增量**（物理显存 17.10GB）：

  | num_ctx | qwen3 显存 | + r1(5.67) + bge-m3(0.66) | 占比 |
  |---|---|---|---|
  | **4096** | 9.65GB | 15.98GB | **93.4%** ✅ 选定 |
  | 6144 | 10.13GB | 16.46GB | 96.2% ⚠️ 余量仅 0.64GB |
  | 8192 | 10.47GB | 16.80GB | 98.2% ⚠️ **越过 97% WDDM 线**（同档实测吞吐 43→32 tok/s） |
  | 32768 | 14.37GB | 20.70GB | 121% ❌ |

  **别"顺手调大"**——先算需求侧：最坏输入（4000 字**纯中文无空格**）实测 = **3528 prompt token**，
  4096 净余 312，本来就够。调大是**用确定的显存代价换用不到的空间**。

**⚠️ 两个必踩的坑**：
- **清 env 必须连"当前进程"一起清**：`[Environment]::SetEnvironmentVariable(...,$null,'User')`
  **只改 registry，已运行进程树的环境块不会刷新**；直接 `Start-Process` 会把**旧值继承给子进程**
  ——表现为"重启了还是老行为"。必须先 `Remove-Item Env:OLLAMA_KEEP_ALIVE` 再启动。
- **冷加载成本要算进去**：实测 qwen3:14b 从磁盘冷加载 **8.75s**。驻留窗口给太短（默认 5m）
  会让**阻塞型 `SessionStart` 钩子**明显变慢——这正是"不能一刀切改回 5m"的量化依据。

**防回潮自检**：`ollama ps` 的 `expires_at` 不应是 `2318`（**除非**是明确要常驻的嵌入模型）；
改 env 后**必须复验一次**（旧 env 继承会骗你"已经生效了"）。

**案例**：2026-09-14。

---

### 模式 25：新增数据源塞进共享表/共享检索面 → 既有工具被污染（自造回归，套件全绿也测不出）

**症状**：给某组件加新能力后**既有工具的输出变了**——本例给 cerebellum 加"Skill 语义召回"，
初版把 skill 索引进 `semantic_entries`（`source='skill'`），于是 `cerebellum_memory_search`
把 **129 条 skill 当记忆命中**返回；更坏的是 ref 被映射成 `memory:<skill名>`，
`context_expand("memory:...")` 反查到 **skill 正文**。表现不是报错，而是"检索结果里混进了
不该有的东西" + **常驻 token 税**。**全套回归测试仍全绿**——因为没有任何用例断言
"既有检索面里不该出现新数据源"。

**根因**：复用共享表 = 复用了共享**检索面**。检索是按 `source` 过滤的宽松设计（只挑
`source != 'note'` 之类），新数据源一进来就自动进了别人的候选集；而 ref/命名空间
（`memory:<key>`）是**按表语义**拼的，跨类数据同表必然命名冲突。

**定位（先看真实输出，别只看测试）**：
1. 直接调**既有工具**（本例 `cerebellum_memory_search` / `skill_recall`）看返回值里
   是否出现新数据源的标识；
2. 反查 ref 解析：把工具返回的 ref 原样喂给"展开"接口，看它解析到哪张表的哪一行；
3. 数一遍：新数据源的条数是否 1:1 出现在既有工具的返回里（本例 129 ↔ 129）。

**修复**：给新数据源**独立表**（本例 `skill_index`，**惰性建表**、不动既有 schema 路径），
并提供陈旧行清理（`DELETE … WHERE name NOT IN (发现集)`）。**不要**给既有表加
`WHERE source != 'skill'` 这类补丁——那是把耦合往后拖，且每加一个数据源就要改一处。

**防回潮**：
- 复用表结构前先问一句：**"这条数据会不会污染既有检索面？"**；
- 新增数据源必须有一条**面污染回归**：断言既有工具（按名字逐个枚举）的返回里
  **不出现**新数据源的标识；只断言"新功能能用"不算数；
- 命名空间（`ref`/`key` 前缀）与存储表**一一对应**，跨类共用一张表就是埋雷。

**案例**：2026-09-15，cerebellum 上下文门控三件套（skills 从 `semantic_entries` 迁到
独立 `skill_index`）。

---

### 模式 26：给结果加"预算/裁剪层" → 硬不变量 + 默认值必须逐字节回退旧行为

**症状**：给检索类工具加 `max_tokens` / `detail` 之类裁剪参数后，出现两类问题：
① **旧调用方行为变了**（响应结构/字段位置被挪动、默认值不再等价）；
② 新逻辑**偶尔超预算**（配额分摊 + 回填 + 升档多轮下来 `used > max_tokens`）。

**根因**：裁剪层夹在"检索"与"消费"之间，是**新增的控制面**。控制面一旦默认开启就改变
既有契约；而多轮装配（配额 → 全局回填 → `auto` 升档）如果只在某一轮校验预算，
后续轮次很容易把总量推过线。

**修复（三条不变量，缺一即错）**：
1. **`used_tokens <= max_tokens` 恒成立**，且**每一轮**装配前后都要可验证；
   装不下的条目**宁可丢弃**，绝不硬截断到低于摘要下限（截断会产生"看起来有内容、
   其实半句话"的假阳性）；
2. **默认值 = 旧行为逐字节一致**：`max_tokens<=0` / `detail="full"` 必须走原路径，
   新字段**只增不改**（原有 key 一个不动、不挪层级）；
3. **失败要 fail-open**：预算装配本身异常时**回退全量**返回，不能因为"省 token 失败"
   把检索结果整层丢掉（省 token 是优化，丢召回是故障）。

**测试设计（本模式最容易翻车的部分）**：
- **断言要写在不变量的方向**：`used <= budget`、`0 < kept < 全量`（"有裁剪但非全丢"）。
  ⚠️ 不要断言"预算宽裕时必须只发摘要档"——`detail="auto"` 在预算够时**合法升档到全文**，
  那是设计行为，按它断言会得到**假红**（本例把预算收紧到 200 才真正走到门控分支）；
- **每 case 独立 DB**：共用一份库会让前面 case 的行污染后面 case 的检索断言，
  表现为"单独跑绿、合起来红"的顺序依赖；
- **假向量要按"字符集合(presence)"造，不能按计数**：计数版会让长文本被自身长度主导，
  短 query 与长 content 的余弦被稀释到 ~0.01，阈值判定全错（真实 embedding 不这样）；
- **hermetic 必须连外部端点一起关**（本例 `RERANK_URL` 置空），否则测试真发网络请求；
- Windows：`TemporaryDirectory` 退出时若 SQLite 连接还开着 → `PermissionError [WinError 32]`，
  调试期改用固定临时目录、不删。

**防回潮自检**：加裁剪参数后跑一遍**旧调用签名**（不传新参数）的回归；
再跑一遍"新参数 = 0/关闭"的等价性断言。

**案例**：2026-09-15，cerebellum `apply_budget` / `context_pack` /
`CerebellumMemory.search(max_tokens=, detail=)`（10 case / 52 断言全绿；
实机 `context_pack` 27 候选 → 8 条 / 394 ≤ 400 tokens，全文 5989 → 省 93.4%）。

---

### 模式 27：门禁报红 → 先定性「本改动引入」还是「既有债务」，判据 = 检查器的输入集合

**症状**：`land_check --quick` / pre-commit / CI 报红，但红的那一项**看着跟本次改动无关**
（本例 file-size 门报 `core/mcp_servers/router_mcp_server.py: 2301 lines`，而本次只动了
`.deepcode/skills/deepcode-cerebellum/`）。

**判别（30 秒，不猜）**：**看检查器怎么选文件**，而不是看它报了什么。
```bash
sed -n '1,40p' scripts/check_file_sizes.py     # 本仓：git ls-files '*.py' → 只查「被 git 跟踪」的文件
git ls-files .deepcode | wc -l                 # 0 ⇒ .deepcode 根本没进检视范围
git check-ignore -v .deepcode/skills/...       # .gitignore:236:/.deepcode/
git ls-files <被报的文件>                       # 有输出 = 它早就被跟踪 ⇒ 债不是今天欠的
```
本例结论：被报文件**有 git 历史**（既有债务），而本次改动的目录被 `.gitignore` 排除
⇒ **本次改动对这道门不可见**，红与本改动无因果关系。反之，若报的是**新跟踪文件**，
就必须当场处理。

**修复/处置**：
- 既有债务：**不要**往 `.size-allowlist` 加行糊过去（本仓明文禁止"往 allowlist 加新文件"），
  要么拆文件降到阈值下、要么单独立项，并**明确告知用户"这道门红与本次改动无关"**；
- 本改动引入：按模式 12/14 的路径当场修（对齐 CI pin 工具版本、逐 hunk 自查）。

**⚠️ 反向盲区（同样重要）**：被 `.gitignore` 排掉的目录（`.deepcode/`、`*.ini`、
`cli.js` 等派生文件）**既不会被这些门拦住，也不会被它们检查**。
在那里做的改动等于"门禁全绿但零覆盖"——必须靠**实机端到端**自证
（本例：MCP stdio 真握手 + 真 Ollama + 真 DB 调 4 个工具）。

**案例**：2026-09-15，cerebellum 上下文门控三件套（4/5 门通过，file-size 门为既有债务）。

---

### 模式 28：门禁「在磁盘上」但「不在仓库里」→ 钩子永远不执行，且绿得毫无信息量

**症状**：一切看着都对——钩子配置文件是 tracked 的、脚本文件在磁盘上确实存在、跑一下也可能「通过」。
但**新克隆/CI 上这套门等于不存在**；更糟的是本机**也可能从未真正执行过**。

**判据（三问，别读散文）**：① 这个门**谁在依赖**？② 被依赖的文件**在 git 里吗**？
③ 上次「通过」时，它**到底跑没跑**？
```bash
git ls-files --error-unmatch -- scripts/check_local_paths.py   # 有输出才是 tracked
git check-ignore --quiet -- <path> && echo IGNORED             # 刻意排除 ≠ 疏漏
git diff --cached --name-status                                # 钩子真正读的输入集合是什么
```
本例：`.pre-commit-config.yaml`（tracked）的 `check-local-paths` 钩子 `entry` 指向
`scripts/check_local_paths.py`（**untracked**）；同批还有 `verify_transparency_log.py`、
`check_ledger_landings.py` 与它读的 `.local-paths-allowlist`。**「文件存在」骗过了所有肉眼检查**。

**两个必须记住的后果**：
1. **`--staged` / 目录型门，输入集合为空时照样 `exit 0`** —— 一个从未被触发的门与一个全通过的门，
   在输出上**完全一样**。要判「跑没跑」，看它的**输入集合**（`git diff --cached` 有没有东西、
   文件清单是不是空），而不是看退出码。
2. **allowlist / 配置缺失时不报错，只是以「零例外」静默运行** ⇒ 本机过、别处红，
   或反过来（本例 allowlist 一缺失，被它豁免的那条规则就永远生效不了）。

**修复**：把**被人依赖的落点**一并纳入 git（本例 3 脚本 + allowlist，只暂存这些，
不动工作区其余脏改动）；给检查器加**跟踪态**一道：`git ls-files --error-unmatch` 判 tracked、
`git check-ignore --quiet` 判「刻意排除」，只有 **untracked 且未被 ignore** 才算缺陷。
既有的大片未跟踪「个人层」（见常见坑）**不要删也不要 hide**，用
`KNOWN_UNTRACKED` 冻结成**棘轮**：今日债不红、新债即红、已入库的提示移出白名单让集合收缩。

**⚠️ 纳入 git 之后必须再跑一次**：长期未执行的门第一次真跑，往往立刻露出自己的崩溃
（本例钩子因 `text=True` 按 cp936 解码中文 diff 抛 `UnicodeDecodeError`，见模式 1 变体）。
「把它加进 git」不是终点，「它第一次真跑并给出正确结论」才是。

**同族的更上一层（2026-09-16，同一仓库第三次踩到同一模式）：「门禁整层从未执行」**。
三个脚本入 git 后 `git commit` 仍然一律失败，报的是
`ExecutableNotFoundError: Executable '/bin/bash' not found` —— 崩的不是我们的脚本，
是 **pre-commit 自己**：它处于**迁移模式**（`.git/hooks/pre-commit.legacy` 存在），
`_run_legacy()` 会去 `normalize_cmd()` 那个 legacy 钩子，而 legacy 的 shebang 是
`#!/bin/bash` ⇒ Windows 上 `normexe('/bin/bash')` 恒假 ⇒ **配置里每一道门到此为止一次都没跑过**
（`scan-secrets`/`check-file-sizes`/`check-local-paths`…），历次提交只能 `--no-verify`。
判据升级为**四问**：④ **钩子框架自己跑起来了吗**？（`--no-verify` 的历史提交、钩子文件 CRLF、
migration-mode 的 `.legacy`、`SKIP=`、需要联网装环境的 Go/Node 钩子，都是同一层的东西）。
处置：把 legacy 钩子 parked 成显式后缀（**别删**，一行 `mv` 可回退），再让钩子真跑一次看结果；
需要联网的 remote 钩子（如 `actionlint` 要 `proxy.golang.org`）在离线机上只能 `SKIP=<id>` 并写明。

**假绿第二型：门检查的是 index，不是工作区**。`ruff format`（钩子 pin 的 **v0.15.21**）在提交时
报 Failed，而本地 `ruff format --check`（**0.16.6**）全绿——因为该文件的**工作区**已是格式化版、
**暂存 blob 还是旧的**：钩子在临时 checkout 里格式化的**永远是 index 内容**。
⇒ "我这文件明明是格式化好的"是最容易骗过自己的假绿；**本地工具版本 ≠ 钩子 pin 的版本**，
提交前要验的是同一份东西：`git show :<path> | <pinned-tool> --check -`。

**案例**：2026-09-16，HKUDS/DeepCode 本地仓 pre-commit 路径门 + 台账落点自检门（11 条未跟踪落点）。

---

### 模式 29：Skill 门控把 apply 拦下/回滚了 → 先读证据表，别猜「门太严」

**症状**：`skill_apply` 返回 `ok: false`；或提案状态从 `pending` 变成 `rolled_back`；
或「apply 完了但 SKILL.md 看着没变」。第一反应往往是「门控有 bug / 阈值太严」。

**第一步定性（铁律）**：**这不是 bug，是门在做它该做的事**。判据不是感觉，是证据表 ——
`skill_gate_runs`（每次决策一行：`quality_passed` / `retention_passed` / `regression_status` /
`score` / `best_score` / `strictly_better` / `passed` / `rolled_back` / `bypassed` / `evidence`）：

```bash
python cerebellum_cli.py skill_gate_history --skill-name <name> --limit 5
# 或 MCP: cerebellum_skill_gate_history
```

| 读到的现象 | 真实原因 | 处置 |
|:---|:---|:---|
| `quality_passed=0` + `evidence.blocked_at=quality_gate` + `rolled_back=0` | 拦在**写盘之前**（没写自然不用回滚）—— 别误判成「回滚失败」 | 看 `failed_checks` |
| `anti_boilerplate` 挂 | 提案正文是 propose 的**兜底话术**（"建议人工复核失败痕迹"）⇒ **LLM 步的产物没被解析出来**。真因是**格式契约脆弱**，不是模型能力（实测 qwen3:14b 正常输出可解析：全角冒号 `失败模式：` 直接 `IndexError` 抛穿；`**失败模式**:` / `1. 失败模式:` / `## 失败模式:` 一律落兜底） | 修 `_SKILL_PATTERN_SYSTEM` 的解析（容忍全角/加粗/编号），**不是换模型、也不是放松门** |
| `minimality` 挂 | 单次增量 > `GATE_MAX_DELTA_BYTES`(4KB) | 拆小提案，或按需调 env |
| `regression_status=failed/error` | SKILL.md 的 `verification:` 命令真的挂了 | **手动原样重跑那条命令**看真实报错；`error` 含超时/命令不存在 |
| `strictly_better=0` 且 `score == best_score` | **并列不算进化**（算法要求严格 `R_val > R_best`） | 这是设计，不是抖动 |
| `retention_passed=0` | append-only 不变量被破坏（只有人肉改过文件才会） | 查谁动了 SKILL.md |
| **一行 `skill_gate_runs` 都没有** | 门根本没跑到（调用点没接线 / 走了旧代码路径 / 另一个副本进程） | 见模式 22「副本分裂」+ 模式 27「先定性」 |

**假死陷阱**：cerebellum 自己的 `verification` 串了 4 个测试 ≈ **31s**（`test_experience_hardening.py`
独占 ~27s），apply 期间没输出是**正常的**，不是卡死（`GATE_TIMEOUT_SEC=300`）。

**逃生门（都要留痕）**：
- `skill_apply --force` → 落盘但 `trust=forced`，**永远拿不到 `trusted`**（这是刻意设计：绕过证据就不能自称有证据）；
- `skill_rollback --skill-name X` → 还原到最近一次 `pre_apply` 快照（`skill_snapshots` 表）。

**别把「未跑」读成「通过」**：质量门在写盘前拦下时，保留门/回归门**从未运行**，
证据里必须能读出来（`retention_passed=0` + `evidence.retention_ran=false`）。
反过来，任何"没跑却记成通过"的证据表，都是在给未来的自己下套。

**⚠️ 别拿代码注释当运行时事实（本次踩到的元错误）**：诊断 propose 时，我从
`cerebellum_evolution.py:299` 那句 `"""LLM 合并一簇摘要 (qwen2.5:3b, ...)"""` 外推出
「propose 跑在 qwen2.5:3b 上」，把一个**编造的因果故事**写进了新文档、新 skill 和记忆。
真相是：该模块有 **9 处 qwen2.5:3b 的陈旧注释**（历史残留，全在注释/docstring 里，
**没有任何一处是可执行赋值**），运行时模型是 `LLM_MODEL = env CEREBELLUM_LLM_MODEL or "qwen3:14b"`。
判据阶梯（从弱到强）：
1. **注释/docstring** ← 最弱，可能停在几年前，**只能当线索**；
2. 函数默认值（`inspect.signature(f).parameters['model'].default`）；
3. **env 是否覆盖**（`os.environ.get("CEREBELLUM_LLM_MODEL")`）；
4. **实测跑一次，打印真实请求**（本例：包装 `ollama_generate` 打出 model + 原始输出）← 只有这层算证据。

同族：`docs/` 说「常驻显存」但请求体没带 `keep_alive`（见 dsh-harness-repair）、
registry 里改了 env 但活进程没继承（模式 24）。**凡是「文档说 A」，都要落到「实测是 A」才算数。**

**案例**：2026-09-17，cerebellum E3 的 `apply → trust=trusted` 原来是**人工拍**的（无任何机器证据），
接了 WikiSkill Algorithm 1 的 GATE 步 + 快照/回滚后，trusted 只在回归真跑通时给出。
同日同一轮里，`skill_evolution_propose` 的兜底话术被查出真因是**格式契约脆弱**而非模型能力
（全角冒号会 `IndexError` 抛穿且**无 try/except**）—— 见上表与 ④ 判据阶梯。

---

### 模式 30：行尾是 CRLF → bash 脚本「跑到最后一行才死」，而 `bash -n` 检不出

**症状**（2026-09-19，真实案例）：用技能模板生成的向导脚本，前面几百行全部正常（交互、提示、
分支都对），**最后一行**报 ``finish: command not found``（rc=127）。把那一行删掉或挪走，
故障就跟着挪到新的最后一行；同一模板生成的另一个脚本报 ``<别的命令>: command not found``。

**根因**：文件是 **CRLF**（Windows 编辑/复制所致）。bash 把行尾的 `\r` 当作**词的一部分**：
带参数的命令（`say "..."`、`note "..."`）看不出来（只是参数尾部多个不可见字符），
**不带参数的命令**（`finish`、`pause`、`exit`）就变成 ``finish\r`` 这个**不存在的命令名**。
所以故障有两个指纹：**总落在最后几行** + **只砸无参调用**。

**为什么难查**：① `bash -n`（语法检查）**通过**——`\r` 是合法字符，不是语法错误；
② 前面一切正常，看着像"逻辑 bug"；③ 报错只说 `command not found`，绝口不提行尾。

**判据（拿证据只要一条命令）**：
```bash
# ① 字节法（首选；语言无关的真相，Windows 侧 python 要用它认得的路径）
python -c "d=open(r'F.sh','rb').read(); print('CRLF', d.count(b'\r\n'), 'LF', d.count(b'\n'))"
# ② tracked 文件用 git 的权威判定：i/lf w/crlf = 索引 LF、工作区 CRLF
git ls-files --eol F.sh
# ③ 肉眼确认某一行（行尾 ^M$ 即 CRLF）
sed -n '<报错行号>p' F.sh | cat -A
```
**⚠️ 别用 `grep` 查 CR（2026-09-19 本机实测）**：`grep -c $'\r' F.sh` 与 `grep -cP '\r$' F.sh`
在 MSYS/git-bash 下**对"全 CRLF"和"全 LF"两种文件给出同一个数**（前者返回**行数**——CR 被剥成
空模式 ⇒ 匹配每一行；后者恒返回 **0**）⇒ **零判别力**，比误报更坏（它会让你放心）。
**判据本身必须先做正负对照**：拿一个已知 CRLF 与一个已知 LF 文件各跑一次，
两者结果**必须不同**，否则是仪器坏了（本轮正是先信了 grep 的"CR=0"，差点把真 CRLF 判成干净——
这是本轮第二个"判据自己坏掉"的实例）。

**修复**：`tr -d '\r' < F.sh > F.sh.lf && mv F.sh.lf F.sh`（**先备份**），
修后**双验**：`bash -n F.sh` 通过 **且** 字节法 `d.count(b'\r\n')` 为 0。

**真身往往不在你手里这个脚本**：本例根因是**技能模板**——
`.deepcode/skills/wizard/template.sh`（CR=204）、
`.deepcode/skills/diagnosing-bugs/scripts/hitl-loop.template.sh`（CR=44）。
**只修生成物 = 下次必犯**，必须回到模板修（同模式 2 的"修用法不修源头"）。

**为什么偏偏是技能目录**（本仓的结构性原因）：仓库已声明 `*.sh text eol=lf` 且本机
`core.autocrlf=true`，但 `.gitattributes` **只治 tracked 文件**；`.deepcode/` 被 `.gitignore`
覆盖 ⇒ 属性够不到、`git ls-files` 也看不到 ⇒ 门禁/钩子对它是**盲区**（同模式 27：
**门的输入集合决定它的盲区**）。口诀：**同一台机器上，tracked 脚本全 LF、gitignore 里的脚本
CRLF——这不是巧合。**（顺带：`.gitattributes` 自己也是 CRLF，但 git 解析属性文件会剥掉行尾 CR，
声明仍生效——下游证据是 `git ls-files '*.sh'` 的检出物**全为 LF**。判据看**结果**，
不看"文件长得像有问题"。）

### 模式 31：构建/部署描述文件是「布局的过期快照」——且常活在 gitignore 里

**症状**：`docker build` 第一个 `COPY` 就失败，报找不到 `new_ui/frontend/`、`config/` 之类；
或 base image 的 Python 版本低于 `setup.py` 的 `python_requires`。

**根因**：
- **仓库重构（展平）后源码树变了、构建描述文件没跟着变**。本例 2026-09-06 仓库展平
  （`core/`/`cli/`/`app_server/` 直接落根、整个 `new_ui/*` 消失），Dockerfile 仍按上游布局写。
- 这类文件常被 `.gitignore` 覆盖（本例 `deepcode_docker/`）⇒ **门禁的输入集合里没有它**
  （模式 27/28），所以它可以坏很久而**没有任何红灯**。

**修法与判据**：

1. **先确认这份描述文件属于哪个树**。按文件名找会撞上根目录里**别的项目**的同名
   `Dockerfile`（本例根 `Dockerfile` 是个人量化系统的，差点修错对象）。判据：`LABEL`/`FROM`/
   `COPY` 里的每个路径是否都能在**本仓**找到。
2. **构建上下文必须裁剪**。上下文 = 仓库根时会被未跟踪个人层拖死（本例 `tools/` 下 16GB
   解包工具链）。落点选 `<dir>/Dockerfile.dockerignore` —— BuildKit **优先**读它，于是可以
   **完全不碰**受治理的根 `.dockerignore`，冲突面为零。写法：`**` 全排 → 逐个 `!` 回填。
   注意 Docker 是「**父目录命中即不再深入**」，所以"目录里混着垃圾"的（如 `tools/`）必须
   **三段式**：`!tools` → `tools/*` → `!tools/*.py`/`!tools/*.yaml`；写 `!tools/**` 会把 16GB
   全带回来。
3. **只有 `--no-cache` 才算绿**。缓存命中会把**上一版上下文**（含宿主 `__pycache__`/`.pyc`，
   本例 5517 个由 3.14 编译的字节码）原样留在层里，重建**一样报绿**却留着脏层。上下文一改就
   从零构建，并**进镜像**验 `.pyc`/`__pycache__` 计数为 0。
4. **别用 `transferring context: N kB` 判断上下文体积**：BuildKit 第二次起只报**增量**
   （本例真值 20.43MB / 增量 31.43kB，相差 600 倍）。反证要靠「`--no-cache` 下每个 `COPY` 都
   重跑 **且** `pip install -e .` 成功」——后者要求 `setup.py`/`README.md`/`core/` 真在上下文里。
5. **改前按字节法定行尾**（模式 30）。这类文件常是 CRLF，而 `Dockerfile` 的 `\` 续行最怕它。
6. **健康检查要指向真实存活的表面**。HTTP 端口随 web 层一起消失后，`curl /health` 只会永远
   `unhealthy`；换成**进程内自检**（本例 `python -m app_server --verify-runtime`），它同时是
   最好的冒烟测试 —— 因为它真的去 import Agent/provider/MCP/文档内核。

**落地判据**：`docker build --no-cache` 绿 + 容器内 `--version` 与宿主一致 + 自检命令输出逐字段
一致 + `docker inspect .State.Health.Status` = `healthy`。

### 模式 32：编排层的三种「静默绿」——stdio 服务重启循环、headless 两门、状态目录不挂卷

**症状**：
- `docker compose up -d` 报 `Started`、`docker ps` 显示 `running`、日志一片干净 —— 而服务其实在
  **静默重启循环**。
- 容器里 `exec "<task>"` 报 `This workspace is not trusted yet ... rerun with --trust`；**加了
  `--trust` 仍不干活**，模型的结论是「写操作被拒：`mutating tool requires confirmation`」。
- 宿主机上明明授权过一次，容器里每次都要重新授权。

**根因**：
- 镜像默认 CMD 是 **stdio** 服务（本例 `python -m app_server`，读 stdin 的 JSON-RPC）。detached 起来
  stdin 立即 EOF ⇒ 进程 **exit 0**；而 `restart: unless-stopped` **对 exit 0 一样重启** ⇒
  `RestartCount` 一路涨，**日志里什么都没有**。
- 容器内 headless 有**两道必须显式开的门**：① 工作区信任；② 工具权限预设（`ask` 模式要求人工确认，
  headless 无人可确认；日志里 `approval_policy=never / unattended=True`）。二者都以「任务没做完」
  的形式出现，**不报错、不崩**。
- 信任记录存在应用的 project store，容器里即 `~/.deepcode`。`--rm` 容器销毁 ⇒ 记录随之消失 ⇒
  **CLI 明示的「Trust is remembered for this canonical path」在容器里不成立**。

**修法与判据**：

1. **`status=running` 不是健康证据**。判定看 `RestartCount` 与 `lastExit`：
   `docker inspect -f '{{.RestartCount}} {{.State.Status}} {{.State.ExitCode}}'`。
   **exit 0 照样触发 `unless-stopped`** —— 这正是"循环重启"能完全静默的原因。
2. **detached 的 stdio 服务必须 `stdin_open: true`**（compose）/ `-i`（docker run），否则第一个 EOF
   就判它死刑。**反向对照**证明必要性：同镜像不加 ⇒ 25s 内 `RestartCount=8 / status=restarting /
   lastExit=0`；加了 ⇒ `RestartCount=0` + `healthy`。
3. **编排文件里的端口/探针必须与镜像当前形态匹配**。本例旧 compose 仍留 `ports: 8000:8000` +
   `DEEPCODE_PORT=8000`，是 web 层被删后的残留（模式 31 的同一病根：形态变了没人回头改）。
   删挂载前先 `grep -rn "<挂载点名>" core/ cli/ app_server/ utils/` 确认无人引用 —— 本例 `uploads`
   **0 命中** ⇒ 直接删，而不是给仓库根造一个**未被 gitignore 的目录**去"补齐"。
4. **容器化 headless agent 的调用式**：`run --rm -T <svc> exec --trust --access full-access "<task>"`
   —— 两道门缺一不可。
5. **状态目录挂 named volume**：`- deepcode-state:/root/.deepcode`。判据（删卷后三连）：无 `--trust`
   拒 → 带 `--trust` 成 → **再不带也成**（此时容器已 `--rm` 销毁）⇒ 信任确实跨容器存活。
6. **密钥只写变量名不写值**：配置里是 `${DEEPSEEK_API_KEY}` 占位符时，compose 要写
   `- DEEPSEEK_API_KEY`（**不带 `=`**），由 compose 从宿主环境继承，密钥永不落文件。反向同样重要：
   **先确认原编排到底传没传** —— 本例压根没传 ⇒ 服务起来也没有 provider，活体调用必失败。
7. **对照实验别把自己的失败吞掉**：`docker run --rm --restart ...` 是**互斥参数**，一旦 `2>/dev/null`
   盖住，就变成"对照组容器根本没建起来"，白等一轮才靠 `no such object` 发现。**对照组自身的退出码
   要单独校验**，否则对照结论是假的。

**落地判据**：`up -d` 后 `RestartCount=0` **且** `healthy`（不是靠重启撑起来的）+ 活体调用打出真实
`POST https://api.deepseek.com/chat/completions "HTTP/1.1 200 OK"` 与真实工具执行（`→ write` /
`✓ write`）+ **宿主侧经 bind mount 读到产物**（本例 `b'PONG\n'`）。离线自检（`--verify-runtime`）
**不算**活体验收。

---

### 模式 33：间歇故障被判「偶发」就收工 —— 缺的是**共变量**，不是更多重试

**症状**：活体调用偶发 `400 invalid_request_error: The reasoning_content in the thinking mode
must be passed back to the API`（宿主同任务 4 次里 1 次、容器首次就中）。前一份验证记录把它写成
「偶发 1/5，未定性」，并顺手怀疑了两个无关层（provider 适配器丢字段、容器 `httpx2` 比宿主新）。

**根因**：不是偶发，是**被一个未被记录的共变量决定** —— 该轮响应是否吐 thinking 轨迹。
带轨迹 ⇒ 回放时字段有真实值 ⇒ 200；不带 ⇒ 字段整个缺失 ⇒ 400（**100% 同向**）。
代码上的条件过窄（`core/providers/model_compat.py`）：

```python
thinking_enabled = reasoning_active            # effort = None/auto 时为 False
style_thinking_on = bool(style) and thinking_enabled
inject_empty_reasoning_content = style_thinking_on or kimi_thinking_on
```

`reasoning_effort=None` ⇒ 不注入空回声；而 DeepSeek 系端点**默认就思考**（不传 thinking body
仍吐 `◇ thinking · Auto`，这行日志就是证据，是我自己跑出来的、却没和结果配对看）⇒ 服务端要求
该字段**存在**、内容不校验，客户端没给 ⇒ 400 砸在**下一次**请求上（工具结果回放）⇒
**任何多步 agent 回合都可能整轮死**。

**修复**：注入条件从「我们要求了思考」放宽到「**端点可能会思考**」——
`style_may_think = bool(style) and semantic_effort != "none"`（`style` 上游已按模型能力清空过，
故能力门仍在；显式 `none` 时实测服务端认账 `thinking={"type":"disabled"}` ⇒ 不注入才对）。
外加 `tests/test_model_compat.py` 三条：新格子 + 显式 none 边界 + 两条内联负对照。

**证据链（四环，缺一不可）**：
1. **同码**：容器内 `/app/core/providers/*.py` 与宿主逐文件 `sha256` **完全相同** ⇒ 先排除
   「镜像跑的是旧副本」，把范围从「环境差异」压回「代码条件」。
2. **契约直连测**（不读代码猜）：同一 `assistant(tool_calls)` 消息四种形态打真实 API ——
   缺字段 **400**、空串 **200**、非空 **200**、缺字段 + `thinking=disabled` **200**
   ⇒ 服务端只要求字段**存在** ⇒ 该修「是否注入」，不是「注入什么」。
3. **送达**：patch `httpx.Client.send` / `AsyncClient.send` 抓出站 JSON，抓到的那次恰好是
   旧的必挂形态（`has_rc_field=True rc_len=0 tool_calls=True`）且 `status=completed`。
   **单测只证「决定」，wire 才证「送达」**。
4. **收口**：宿主 6 次 + 容器 4 次 = **10/10 completed、0 次 400**，其中 6 次正是旧必挂形态；
   镜像重建后容器内哈希 = 宿主修复后哈希。

**教训**：
1. **判「偶发」前先找共变量**：把每次运行的上下文（本轮有无轨迹、走了哪个工具、哪个 provider）
   与结果**配对**记录 —— 判据常常已经印在同一份日志里。
2. **n=1 的跨环境对比不是对照**：宿主成功一次、容器失败一次就下「容器特有」的结论，等于抛硬币。
3. **「同一份代码」要证不要信**：按**同路径**逐文件 `sha256` 对比，别靠「刚构建过」的直觉。
4. **契约先直连 API 正负对照**：比读代码猜条件快且无歧义，还能顺带定出边界（显式关闭那一格）。
5. **新测试要有判别力**：把条件**临时翻回旧语义，新测试必须变红**；负对照（无能力模型、无方言
   端点）必须仍绿，否则等于「无脑置 True」。
6. **间歇故障的复现率要带样本数写进记录**：`1/4` 与 `1/5` 是同一现象的两个样本，
   别让下一个人以为「不一样」。

---

### 模式 34：重放 harness 对上游的忠实度会**静默过期** —— 「整段输出等值匹配」是门外加一型

**场景**：本机 CI 重放（`~/ci-tools/run-ci-jobs.sh`）每次都白跑 desktop + bundle（约 40 分钟），
但**一个红字都没有** —— 只有 `job-desktop` banner 里一行
`门控说明: 范围门输出不合预期('desktop_changed=false') ⇒ 保守按 true`。

**根因（两层叠加，缺一层都不会坏）**：
1. 上游 2026-09-09 把 `scripts/desktop_ci_scope.py` **改名**为 `scripts/ci_scope.py`
   （本机无任何提示，`git status` 也不动）；
2. harness 既**硬编码**了旧脚本名，又拿脚本的**整段输出**做等值匹配 ——
   而新脚本打印**两行**（多一行 `runtime_changed=<bool>`）⇒ 永远匹配不上。

**为什么难发现（三条，缺一条都会漏）**：
- 兜底方向是「**更保守**」（`true` ⇒ 自动放行、全都跑）⇒ 结果永远"看起来是对的"，只是慢；
- 它**不是红**，是一行 INFO 级说明 ⇒ 只扫 FAIL 的人永远看不到；
- 上游改名**不会通知本机**，而"忠实度"是**对某个 upstream 快照**的忠实度（快照会漂）。

**判据（机械可跑，别靠读代码猜）**：
```bash
# ① 抓手还在不在 —— 新旧两个名字都要试，别只试一个
ls "$TREE"/scripts/ci_scope.py "$TREE"/scripts/desktop_ci_scope.py 2>&1
# ② 手跑一次门，看它到底打印什么（同协议！NUL 分隔用 -z）
git -C "$REPO" diff --no-renames --name-only -z <base> HEAD | ( cd "$REPO" && python3 <脚本> )
```
③ 只要输出形状与 harness 的解析形状不一致，就必须按「**门失效**」处理 —— 不许当成"保守一点"。

**修法（本轮落地）**：`detect_scope()` —— 按**存在性自动选名** → **逐行取 `key=value`** →
解析失败时仍保守 `true` 但**必须**打印可读原因；并把"未给对比基线"独立成第三种情形
（那是 CI 的 `workflow_dispatch` 语义，不是脚本故障）。

**配套（把"假设还成立吗"从记性问题变成机器问题）**：
- `run-ci-jobs.sh doctor` —— 体检作业，**恒退 0：它是体检，不是门**（接进判定链只会制造新的假绿/假红）。
  查：工具链在不在 / TREE 干不干净与 TREE↔REPO 是否同步 / **editable 安装指向哪棵树** /
  CI 作业↔本机作业覆盖度 / 范围门实跑一次 / banner 内嵌步骤名↔CI 步骤名的词面漂移。
- `upstream-health.sh` + 每周一 09:30 计划任务 —— 拉上游、对齐**专用 worktree**、比对
  **作业清单基线** `upstream-jobs.txt`、跑 doctor；上游加/删作业即 `DRIFT` 退 1。

**同族**（共同点：门自己失效，却朝"更好"的方向报）：喂错分隔符给更绿的答案（2.9.11）、
门看 index 不看工作区（2.9.2）、门"在磁盘上"却"不在仓库里"（模式 28）、
以及下面这条「**更保守的兜底也是一种静默失效**」。

---

### 模式 35：Windows 计划任务的「假绿」与「假故障」（两副面孔）

**假绿**：`schtasks /Create` 打印「成功: 成功创建计划任务」、`/Run` 打印「成功: 尝试运行」——
**两者都不能证明动作起来了**。

**实测（本轮）**：`/TR "C:\Users\Raymond Ginger\ci-tools\upstream-health.cmd"` 里的引号被 shell 吃掉，
schtasks 存进 XML 的是被**空格切成两段**的字段：
```xml
<Command>C:\Users\Raymond</Command>
<Arguments>Ginger\ci-tools\upstream-health.cmd</Arguments>
```
⇒ `LastTaskResult=2147942593`（`0x80070001` = `ERROR_INVALID_FUNCTION`），
且**脚本自己的日志文件根本没生成** —— 这条判据比结果码更硬：**动作没到脚本**。

**修法**：`/TR "\"C:\路径 含空格\x.cmd\""`（内层引号），然后**回读 XML 确认**：
```bash
MSYS_NO_PATHCONV=1 schtasks /Create /SC WEEKLY /D MON /TN <名> \
    /TR "\"C:\Users\...\upstream-health.cmd\"" /ST 09:30 /F
MSYS_NO_PATHCONV=1 schtasks /Query /TN <名> /XML | iconv -f GBK -t UTF-8 | grep -E '<Command>|<Arguments>'
```

**行尾**：`.cmd` 必须 **CRLF**。git 会把工作区 CRLF 存成索引 LF（创建时就警告
`CRLF will be replaced by LF the next time Git touches it`）⇒ 用 `.gitattributes` 钉住
`*.cmd text eol=crlf`；取证 = `git ls-files --eol`（正确形态 `i/lf w/crlf attr/text eol=crlf`）。

**排障顺序（从外到内，别一上来就读脚本）**：
1. `powershell -NoProfile -Command "Get-ScheduledTaskInfo -TaskName <名> | fl LastRunTime,LastTaskResult"`
   —— **用英文属性名**：中文 Windows 的 `schtasks /Query` 输出是 GBK，管道给 `grep 状态` 会**什么都匹配不到**
   （第一轮我就被这个误导）；
2. 任务 XML 的 `<Command>` / `<Arguments>`；
3. **脚本自己的产物**（日志/输出文件）在不在；
4. 才怀疑脚本内部逻辑。

---

### 模式 36：压缩修好了一类累积消息，却修不到被 `continue` 保护的**第二类**

**症状**：会话 token 消耗巨大，而压缩**看起来在正常工作**（阈值到了就触发、摘要也确实生成），
上下文就是压不下去。总量突然翻倍，用户以为是「今天」烧的。

**根因**：同一份 `compactSession` 里有**两个互不相交**的累积种群，补丁只覆盖了其中一个：

| 种群 | 标记 | 累积方式 | 状态 |
|---|---|---|---|
| 压缩摘要 | `meta.isSummary` | 每轮压缩新增一条，旧条不回收 | 09-19 已修（保留 1 条） |
| 技能目录 | `meta.skillCatalog` | `appendSkillCatalogMessage` 每次追加 + `mergeSkillCatalog` **纯并集**（只增不减） | 本轮修 |

`compactSession` 对第二类是**显式保护**、不是遗漏：

```js
for (let i = startIndex; i < endIndex; i += 1) {
  if (sessionMessages[i].meta?.skillCatalog) { continue; }   // ← 永不回收
}
```

且请求构造用的是 `listSessionMessages().filter(m => !m.compacted)` —— 所以每一条都会在
**每次请求**里重发。

**量化（实测会话 `eb37176b`）**：21 条存活目录消息、201,543 字符 ≈ **每次请求 50–57k token**，
占该会话 104,725 平均上下文的**约一半**；6042 次请求 ⇒ 6.44 亿总量里约 **3–3.5 亿**是重复目录。

**判据（别只看「压缩有没有跑」）**：
1. 列出压缩逻辑里**所有 `continue` / 排除条件** —— 被跳过的集合才是泄漏候选；
2. 按 `meta` 标记统计 `compacted:false` 的消息分布，看哪一类**计数不随压缩下降**
   （存活计数 ≈ 会话里发生过多少次该侧写入 ⇒ 就是它）：
   ```bash
   python -c "
   import json,collections,sys
   c=collections.Counter()
   for l in open(sys.argv[1],encoding='utf-8'):
       d=json.loads(l)
       if d.get('compacted'): continue
       c[','.join(sorted(d.get('meta') or {})) or '(no meta)']+=1
   print(c)" <session>.jsonl
   ```

**修法**：压缩时**只保留最新一条**，其余标记 `compacted`（与 09-19 对摘要的做法同构）。
`mergeSkillCatalog` / `appendSkillCatalogMessage` **不动** —— 修 append 侧要整数组回写、风险高；
只修压缩侧就能把稳态从 N 收敛到 1~3 条。

**为什么无损（必须逐链路核过才能下手）**：每次追加都由
`mergeSkillCatalog(listPreloadedSkillCatalog(sid), matchedSkills)` 构造，而
`listPreloadedSkillCatalog()` 对**全部**消息取并集、**不看 `compacted`** ⇒ 最新那条已含此前所有
条目的并集，标记旧条**不改变**未来追加的合并结果；`appendSkillCatalogMessage` 的去重判断取
「最后一条」（不论 compacted），也照常工作。

**验证（不能只跑一次普通请求）**：造夹具 → 把 `autoCompactWindow` 压到 20000 **强制走压缩路径**
→ 真跑一次 CLI → 断言塌缩成 1 条**且保留的是最新** → `scripts/test_skillcatalog_patch.py`。
夹具必坑：目录必须是**真数组**（`Array.isArray(meta.skillCatalog)`）；用布尔占位 CLI 根本不认它，
补丁会「看起来没生效」。

**补丁自身的两个坑**：
- **锚点若是自身替换文本的前缀 ⇒ 重跑会二次插入**。加守卫（检测新签名已存在即退出 0）。
  `patch-compact-20260919.cjs` 至今有此缺陷，重打前先 `grep priorSummaryMessages`。
- **存量会话修复要跳过被进程持有的会话**：进程内存里有会话状态，写完会被覆写回去。
  判据 = `Win32_Process` 命令行里有没有 `--resume <id>`
  （`scripts/repair_skillcatalog_sessions.py` 已内置）。

**通用形态**：「同一标记的一族消息只增不减」= 压缩永远压不掉的**地板**。凡看到某类上下文随会话
时长**单调上升**，先问三句：谁在 append 它、谁负责 retire 它、**retire 那段有没有被 `continue` 跳过**。

---

### 模式 37：能力「在磁盘上」却「不在仓库里」——新克隆上整套钩子链**静默不存在**

**症状**：本机跑得好好的小脑钩子链（`session_start` / `pre_compact` / `session_end` / `failure_signal`），
在**另一份 clone** 或换机后**完全不存在**，且**没有任何报错** —— 引擎找不到 `hooks.json` 就当「没有钩子」，
退出码恒 0，日志干净。

**两层根因**
1. **接线文件全在 gitignore 覆盖的目录里**：`hooks.json` 与两个钩子脚本在 `/.deepcode/`，
   共享的 `scheduler.py` 在 `/.dsh/`，两个目录都被**整目录**排除 ⇒ 四个文件从未被跟踪。
2. **命令写的是绝对路径**（`python3 C:/deepcode/.deepcode/hooks/xxx.py`）：即便硬 `add` 进来，
   仓内门禁 `scripts/check_local_paths.py` 也会拦（机器名 / 盘符一变即失效）。

**判据（为什么「改相对路径」是恒等价，而不是碰运气）**
- 引擎**以 workspace 为 cwd** 跑钩子：`core/harness/hooks/engine.py:131` `discover(workspace, …)`
  → `self._cwd = workspace`；`execution.py` 用 `create_subprocess_exec(..., cwd=cwd, env=env)`
  （**exec 形式：无 shell、无变量展开、无重定向**）。
- project 级钩子**只能**从 `<workspace>/.deepcode/hooks.json` 发现 ⇒ 钩子进程的 cwd 必然是
  项目根 ⇒ `python3 .deepcode/hooks/xxx.py` 与绝对路径**等价**，且与机器无关。
- 代价：**不许**在命令里写 `$VAR` / `~` / `|` / `>`（没有 shell 去解释它们）。

**修法三步**
1. `hooks.json` 里四条命令改相对路径（`timeout` 不动）。
2. `.gitignore` **逐级放行**（目录必须先放行，里面的文件才可能被放行）：
   ```
   /.deepcode/*
   !/.deepcode/hooks.json
   !/.deepcode/hooks/
   /.deepcode/hooks/*
   !/.deepcode/hooks/*.py          # 副作用：该目录下以后新增的 .py 会被自动跟踪
   /.dsh/cerebellum-scheduler/*
   !/.dsh/cerebellum-scheduler/scheduler.py
   ```
   放行后必须验**没夹带**：`git status --porcelain` 看多出来的是什么；
   `git check-ignore -v <每个本想继续忽略的文件>`（本例 `settings.json` / `dispatch.log` /
   `usage.json` / 技能目录必须仍然被忽略）。
3. `git add`（**不加 `-f`** —— `-f` 会掩盖「其实还在被忽略」这个事实）→ `git ls-files` 复核。

**三个必须一起握住的事实**
- **已被跟踪的文件完全不受 `.gitignore` 影响** ⇒ 真正让文件在 clone 后存活的是「**进了 index**」，
  不是那几行 `!`。
- **`git check-ignore -v <path>` 命中一行 `!…` 的意思是「不被忽略」**（极易读反）。
- **本仓的根 `.gitignore` 自己就是未跟踪的** ⇒ 你写下的放行规则**不随 clone 走**；
  新克隆靠的是「文件已入库」，不是规则本身。

**配套（否则提交就被门禁拦下）**：pre-commit 的 `ruff` 钩子**没有** `files:`/`exclude:`
⇒ 会 lint 全部 staged `.py`。老脚本入库会立刻红：要么清债，要么按「**不捆绑无关重构**」在
`pyproject.toml` 的 `per-file-ignores` + `.pre-commit-config.yaml` 的 ruff-format `exclude` 里整体豁免
（仓库已有 `core/skills/builtin/** = ["ALL"]` 先例），清债另开一个可评审的提交。

**同族**：模式 28（门禁「在磁盘上」却「不在仓库里」）、模式 27（`.gitignore` 让门禁看不见文件）、
模式 30（行尾字节法）。

---

### 模式 38：未跟踪文件既不在安全网里，也不在归因与仪表里

**根因一句话**：状态只要**没进 index**，就同时从"可恢复性""改动归因""仪表口径"三张网里漏掉。
三个症状一起出现时，别分别当三件事修。

**(a) 覆盖 = 永久损失。** 用 Write 覆盖一个**未跟踪**（`??`）文件后，它不在 git 历史、不在暂存区、
也不在悬空 blob 里。本轮实测：`git fsck --lost-found` 扫 **31 012** 个悬空 blob 逐个 grep，**零命中**；
会话转录里也没有（那一版不是经 agent 写入的）。⇒ **写前必读**不只是工具约束，它是这里**唯一**的
撤销机制。反过来说：只有**已入库**的文件才有"上一版"可取。

**(b) `git diff` 看不见未跟踪文件 ⇒ "我改了哪几个文件"的归因系统性偏低。**
判据仍是**检查器的输入集合**（同模式 27）：同一棵工作树，`git diff` 报 **23** 个文件，
`git status --porcelain` 报 **270** 个条目（含 `??`）。要回答"这轮动了什么"，
**两条命令都要跑**，否则会把 247 个未跟踪条目当成"不存在"。

**(c) 否定结论（"没有这个仪表"）必须先校准再下。** 本轮第一次搜索按**错的字段名** grep（`tool=`）
得 0，差点写下"没有工具仪表"——真实字段是 `event=`，样本一直在文件里。⇒ 下否定结论前先
`head`/`tail` **一行真样本**对照字段名。**0 命中 ≠ 0 存在**，也可能是你的筛子错了。

**两个同源附带发现（都是"落点不跟预期走"）**
- **钩子日志落点不跟 env**：用 `CEREBELLUM_STATE_DIR`/`CEREBELLUM_DB` 做隔离探针，DB 隔离**成功**
  （`db=…probe_pos.db`，生产库 `skill_signals` 仍为 0），但 `dispatch.log` **仍写进宿主生产日志**
  ⇒ "完全隔离地验一次钩子"目前做不到；落地探针要**预期它在生产日志留一行并主动披露**。
- **同一份日志中英混编码**：调度器写中文时按 cp936 落字节，读回是 `ʧ���ź��Ѽ�¼`
  ⇒ 事后解析别假定可整体解码，逐行 `errors="replace"`。

**同族**：模式 27（先定性）、模式 28 / 模式 37（在磁盘上却不在仓库里）。
**证据**：`scripts/cost_census.py` 版本说明段（含损失披露）；`logs/llm.jsonl`；
`<host>/cerebellum-scheduler/dispatch.log`。

---

### 模式 39：同一个事实有两个真相源 —— 而且**两个都不是权威**

**症状**：成本/账目类数字"看起来在多处维护却对不上"。本轮实例：**两个不同档位的模型在成本账上同价**
（网关日志 276 次调用被记成"一个模型一个价"），档位拆分在账上不可见。

**根因（第一层：家族兜底把两档压成一行）**：同一事实（DeepSeek V4 的窗口与牌价）在**两处**声明 ——
路由层（`core/mcp_servers/router_mcp_server.py` 的「成本表（¥/百万 tokens）」）和模型目录
（`core/providers/catalog.py` 的 seed）。路由表**有** `deepseek-v4-flash/pro` 两档，
catalog **一行都没有** ⇒ 解析器落到 `("deepseek", deepseek-v3)` **家族兜底**，
于是 **flash 与 pro 同时继承 V3 的价（0.27/1.10）**，且 V4 连**窗口**也继承了 V3 的 128K/8K
（真实是 **1M/384K** ⇒ 凡按 catalog 排预算的压缩逻辑**早触发约 8 倍**）。

**根因（第二层，更贵的一课：仓内的两张表都是错的）**：路由表注释写着"逆向恢复官方 CNY 牌价"
（`¥1/¥2`、`¥3/¥6`），但厂商页的 in:out = **1:4**，而 ¥1/¥2 是 1:2 ⇒ **自证矛盾**。
我第一版修复直接抄了这张表，据此写下的 `128K/8K`、`0.14/0.29`、`0.43/0.86` **全是错的**，
本模式第一版还把这些数字当"真价"记了下来。回源厂商页
（`https://api-docs.deepseek.com/quick_start/pricing`，2026-09-27 读）才有真相：
`deepseek-flash`（厂商当前名）高峰 **$0.30 / $1.20**、`deepseek-v4-pro` 高峰 **$1.32 / $3.96**、
窗口 **1M / 384K**；`deepseek-v4-flash` 是**退役别名**，仍解析、仍按 Flash 计价（厂商脚注 1）。
⇒ **"仓库里的表 + 注释自称官方"不构成价格证据**；发布价格前必须回源厂商公开页，
并把 **URL + 读取日期**写进注释。

**修法（四步，可复用）**
0. **先定权威源，再抄数**：`grep -rn "<模型名>" --include=*.py core/ scripts/` 找出仓内所有声明后，
   **别信任何一张** —— 先回源厂商公开页核对，再用它给仓内各源排序（谁过期、谁只是缓存）。
   判据：仓内数与厂商页**自洽**（如 in:out 比、窗口量级）；不自洽就以厂商页为准，并记下 URL + 日期。
1. **补精确行 + 补家族规则**：`_SEED` 加两档（**连窗口一起补，别只补价**）；`_FAMILY_RULES` 加
   `("deepseek-flash", flash)` 与 `("deepseek-v4", flash)`，**都排在 `("deepseek", v3)` 之前**
   （前缀匹配有序，长前缀必须在前，否则永远匹配不到）。
   未见过的新档位宁可继承**最便宜**档，也别继承上一代（预算守卫宁可少计不可多计）。
   **同一模型的两个名字（现名 + 退役别名）各占一行、指向同一组数** —— 否则账目按"拼写"而不是按模型分裂。
2. **一行只能写一个价 ⇒ 分时定价取上界**：厂商按高峰/闲时两档计价（闲时 = 高峰 × 0.5），
   而 catalog 行只有一个数 ⇒ 取**高峰价**：与普查输出的"$上界"口径一致，且对预算守卫是安全方向。
3. **换算口径跟随既有先例**：厂商以 CNY 报价时，catalog 的 `glm-5.2` 行已用 **¥7 = $1**
   （¥8/¥28 → 1.14/4.0），照抄同一除数，别自创汇率；V4 厂商页本身就是 USD ⇒ 直接用，别来回换。

**判据（怎么知道修对了）**：不是"测试绿"，而是**普查数字变了且结构合理**：
`scripts/cost_census.py` 的 ④ 从 `priced_by=family:deepseek`（flash/pro 同一行）
变成两行 `priced_by=seed`，且 flash / pro 金额**分开**。
（⚠️ 别预设方向：修正后 flash 高峰 0.30/1.20 **略高于** v3 的 0.27/1.10 ——
"廉价档被高估、所以金额会降"是抄错表时的错觉。）

**回归锚点**（`tests/test_catalog.py`）：档位价必须**拉开**（pro > flash）、
**日志里出现过的每种拼写都必须落到同一条 seed 行**（`deepseek-v4-flash` /
`deepseek/deepseek-v4-flash` / `deepseek-ai/DeepSeek-V4-Flash`，靠前缀剥离归一）、
未入册的新档位不许继承上一代价格（`family:deepseek-v4` ≠ v3 的价）。

**第三层（2026-09-27 续修本地路由表新增）：一个事实的"复述点"比你以为的多 —— 连显示公式在内**
- 回源后要改的**不止**那张表：同一组数在同一文件里还有多类复述点（**文件头 docstring、TIER_POLICY 注释块、
  通道 `note`、工具 docstring、缓存注释，以及为"旧值"留的对照注释**）。改完必须做**全量**残留扫描：
  `grep -n "¥1/¥2\|¥3/¥6\|(¥1)\|(¥3)\|¥0\.02\|0\.025" <file>`；
  **⚠️ 别接 `head`** —— 第一轮 `| head -30` 把 `router_mcp_server.py:2200-2203` 的 4 处数字截掉了，
  差点留成"半改"（先 `grep -c` 记总数，再逐条看全文）。
- **最阴的一类：把"权重"字段渲染成价格**。`TIER_POLICY` 通道里的 `cost: 1` / `cost: 3` 看着像相对权重，
  但在 `_format_tier_output()` 里被写成 `f"¥{ch['cost']}/¥{ch.get('cost_out', ch['cost']*2)}"`
  ⇒ **它就是价格展示**（`cost_out` 缺省 `cost*2` 还会再造一个错价如 `¥2/¥4`）。
  ⇒ 定站点要搜**渲染表达式**，不只搜字面量；改价时 `cost` / `cost_out` **成对**给。
  改前还必须确认它不参与**选路排序**（本例只有 `for ch in policy["channels"]` 与显示，`sorted()` 仅用于统计
  ⇒ 改价不改行为；若某处真按 cost 排序，改价就是**行为变更**，得单独评估）。
- **¥ 口径只在中文页**：厂商英文页 `.../quick_start/pricing` 只有 USD（$0.30/$1.20、$1.32/$3.96），
  中文页 `.../zh-cn/quick_start/pricing` 才有 ¥（高峰 **2/8**、**9/27**）。**两页不可混用、也不许用汇率换算**；
  本仓 `MODEL_COSTS` 是 ¥ 口径 ⇒ 必须用中文页。官方分时：空闲 = 高峰 ×0.5，
  高峰 = 北京时间周一~周五 9:00-12:00 / 14:00-18:00（不含法定节假日）。
  真值比价（命中:输入:输出）= flash **1:50:200**（0.04:2:8）、pro **1:30:90**（0.30:9:27）——
  旧注释自称的 1:50:100 / 1:120:240 同样错 ⇒ **比价是最快的自洽校验**（同第一层手法）。
- **改配置表 ≠ 已生效**：`MODEL_COSTS` 在**进程启动时载入**，改完文件 live MCP 仍返回旧值
  （实测：改完再调 `router_status()` 仍报 `¥1/¥2`）⇒ 交付必须声明"**须重启该 server**"，
  别把"文件已改 + 渲染函数跑通"说成"已生效"。
- **验证要走真函数**：`importlib` + `exec_module` 拉起模块直接调 `_format_tier_output()` / `router_status()`
  （该模块有 `__main__` 守卫、无顶层调用 ⇒ 导入安全；**但 1990 行有平级 `import cache_prewarm`，
  须先把该目录插入 `sys.path`**）。本机控制台 GBK，脚本里打印 `¥`(U+00A5) 会 `UnicodeEncodeError`
  ⇒ 加 `PYTHONIOENCODING=utf-8`。

**同族**：模式 24（驻留/上下文两笔账）、模式 26（预算层默认值必须回退旧行为）。
**证据**：`core/providers/catalog.py` V4 seed 段注释；`logs/llm.jsonl` 283 条；
`tests/test_catalog.py::test_deepseek_v4_tiers_are_priced_apart`；
`core/mcp_servers/router_mcp_server.py`（本地 ¥ 表 + 13 处复述点，+39/-30）；`.deepcode/verification.md` 的「2026-09-27（同日续）」节。

### 模式 40：目录 ACL「先剥后授」＋目录授权缺 `(OI)(CI)` → 子树 DACL 被清空 → `EPERM: operation not permitted, open`

**症状**：用户在 TUI 里选模型（`/MODEL` → `selectItem`）**整进程崩**，栈恒定落在
`writePrivateFile → fs.writeFileSync → binding.writeFileUtf8`：

```
Error: EPERM: operation not permitted, open 'C:\deepcode\.deepcode\settings.json'
  errno: -4048, code: 'EPERM', syscall: 'open', path: 'C:\deepcode\.deepcode\settings.json'
    at writePrivateFile (.../@vegamo/deepcode-cli/cli.js:56700:7)
    at writeSettingsFile (cli.js:57282) → writeProjectSettings (57293) → writeModelConfigSelection (57303)
```

**先定性**：`EPERM`/`EACCES` 是**权限判定**，不是占用也不是只读 —— 同一文件连 `cp`（**读**）都被拒，
`Attributes` 只有 `Archive`（无只读位），也没有第二个 CLI 进程持锁。真实状态是 **DACL 里一个 ACE 都没有**
（`(Get-Acl <p>).Access.Count = 0`，SDDL `D:AI` / `D:PAI`）⇒ **连属主都打不开**；libuv 在 Windows 上把
ACL 拒绝映射成 `EPERM`（POSIX 才是 `EACCES`），所以形态看着像「文件被占用」。

**根因（一条链，全部实测）**：
1. `packages/core/src/common/private-storage.ts`（bundle 同源）的 `restrictWindowsAcl()` 把两步写成
   **`/inheritance:r` 在前、`/grant:r <user>:F` 在后**，且**对目录也只授 `F`、没有 `(OI)(CI)`**。
2. `writeSettingsFile()` 的顺序是 `ensurePrivateDirectory(dirname(settingsPath))` **再**
   `writePrivateFile(settingsPath)`（cli.js:57281→57282）——**对目录的剥离紧挨着对文件的写入**。
3. **关键实测**：`icacls <目录> /inheritance:r`（**不加 `/t`**）**会传播到子项**；子项若其 DACL
   完全由**继承** ACE 组成（父目录有可继承 ACE 时新建文件**只有继承 ACE**，实测 6 个 `(ID)` 项、
   **没有** token 默认 DACL 兜底），剥离后**剩 0 个 ACE** ⇒ 立刻不可打开。
4. 于是同一次调用里紧接着的写就抛 `EPERM`：**目录被剥的那一刻，`settings.json` 已经打不开了**。
   目录本身随后被授了 `F`，所以它「看起来正常」，**故障只在子文件上现形**（本机 `.deepcode` 下累计
   **17 个** 0-ACE 落点，跨 09-03→09-27 ⇒ 这是**复发**形态，不是一次意外）。

**1:1 复现（不重写逻辑，直接驱动生效产物里的真函数）**：
`.deepcode/cli/.acl-wedge/repro-empty-dacl.cjs <cli.js>` 从 bundle 里切出
`windowsIdentity / restrictWindowsAcl / writePrivateFile / ensurePrivateDirectory` 原样 `eval`，
在临时工程里按生产顺序跑一遍：改前 `before ACEs=5 → after .deepcode ACEs=1 / settings ACEs=0`
+ `REPRODUCED: EPERM open …settings.json`；改后 `settings ACEs=1` + 写入成功。**A/B 用同一 harness**，
负对照 = 未打补丁的 `.bak`（判据是**同一输入下的输出差**，不是「改完看着对」）。

**修复（三层）**：
1. **救现场**：逐个 `icacls <file> /grant:r "<DOMAIN\user>:F"` 恢复 0-ACE 落点；给被加固坏的目录补
   **可继承**授权 `icacls <dir> /grant:r "<DOMAIN\user>:(OI)(CI)F"`；其余落点 `/reset` 重新继承。
   顺序**先目录后子项**，否则 `/reset` 会继续「继承」到空集合。
2. **根治生效产物**：`.deepcode/cli/.acl-wedge/patch-private-storage-acl.cjs <cli.js>`
   —— **先授后剥**（授权失败 ⇒ 继承 ACE 原样保留，路径仍可用）+ 目录授权改 `(OI)(CI)`；
   唯一命中断言 → 写 `.patched` → 拷成 `.mjs` 跑 `node --check` → 覆盖，备份
   `.deepcode/cli/cli.js.bak-20260927-173552-aclwedge-global`。**自愈性质**：带 `(OI)(CI)` 的授权
   本身会把被剥空的子项重新授回来（实测子项恢复 `(A;ID;FA;;;user)`、可读）。
3. **可重打**：`npm i -g @vegamo/deepcode-cli` 整文件覆盖 ⇒ 脚本必须留 + 幂等守卫（见到 `(OI)(CI)F` 即退出 0）。
   ⚠️ 上游 TS 源（`deepcode-cli-source`，分支 `pr/private-storage-and-key-hash`）**仍是旧写法**，
   重建 bundle 会复发 —— 合流/PR 时必须同步这一处。

**判据（怎么知道修对了）**：
① 复现 harness 从 `exit 1 / EPERM` 变 `exit 0`（A/B 都用真 bundle 代码，不靠人眼）；
② 补丁后 `grep -c '(OI)(CI)F' cli.js` = 1 且 `node --check` 通过、`restrictWindowsAcl` 计数不变（4）；
③ 全树空 DACL 归零（`Get-Acl … .Access.Count -eq 0` 扫一遍，含 `~/.deepcode` 与仓库根）；
④ 同一目录再跑 `ensurePrivateDirectory` 不再产生 0-ACE 子项。

**防回潮**：
① **`icacls /inheritance:r` 是目录级传播操作**：对任何「内容由别人写」的目录做加固前先问
   「子项会不会只剩继承 ACE」；加固顺序永远是**先授（且带 `(OI)(CI)`）后剥**。
② **同一语义的两份实现会漂移**：仓内 Python 孪生 `core/private_storage.py:_restrict_windows_acl`
   已是对的（先授 → 再剥 → 再删宽泛 SID，docstring 原文「the previous strip-first order could leave
   a path with no usable ACE and make it unopenable」）⇒ 修一处后 grep 另一处。
③ **返回 false 却被忽略的加固函数 = 静默危险态**：本轮 `catch { return false; }` 之后没有任何调用方
   检查返回值，于是**失败与成功在调用点毫无区别**（与模式 19 的「静默」同族）。

**同族**：模式 17（ACL 修复在热路径 + 先授后剥的 fail-safe 语义）、模式 19（静默失败家族）。
**证据**：`C:\deepcode\.deepcode\settings.json` 改前 SDDL `D:AI`（0 ACE）→ 现在
`D:AI(A;;FA;;;<user>)`；`.deepcode` 目录 `D:PAI(A;OICI;FA;;;<user>)`；两套 harness 的 A/B 输出；
`Get-Acl` 全树空 DACL 计数 17 → 0。

**0.4.3 状态（2026-10-07 升级后实测）**：上游 0.4.1–0.4.3 **整体删除了 private-storage ACL 模块** —— vanilla 0.4.3 中 `restrictWindowsAcl` / `icacls` / `writePrivateFile` / `ensurePrivateDirectory` 全部 0 命中⇒ strip-first 的清空向量随代码一起消失，`patch-private-storage-acl.cjs` **目标不存在、跳过不打**（硬跑会 `found 0 (expected 1) -> abort`）。升级后复测：`settings.json` ACE=1、`.deepcode` 全树 0-ACE=0。判据 = 打补丁前先在 vanilla 里数被补的符号还在不在；模块被删时记录「跳过 + 原因」，不许把 abort 当故障去改锚点。

### 模式 41：构建产物「自检全绿」但内容过期 —— 产物自洽 ≠ 产物现行

**症状**：用户报「<某个 wheel/镜像/部署产物> 是不是有问题」。产物文件**所有自检都绿**——zip CRC 全过、
wheel RECORD 哈希全对、双副本 sha256 一致、文件名合规范——但它（们）是**很久以前的构建**：源码树此后
新增了模块、改了文件，产物**从未重建**。若现役运行链走源码执行（`uv run` / editable install / 源码树启动），
则**线上完全无症状**，雷只在部署/安装路径上（谁按文档 `uv tool install <wheel>` 装它，谁得到缺模块的
残缺桥）——**无症状故障**，直到有人真正使用产物才现形。

**先定性（三分，机械可判）**：产物自检（CRC/RECORD/哈希）只证**自洽**，证不了**现行**。判据 = 产物↔源树
**逐文件 sha256 对账**，差集分三类：`same` 两边一致 / `diff` 同名文件内容漂移（改了源码没重建）/
`src-only` 源码有产物没有（新模块漏装；若打包配置本是整包打入，就是「构建太旧」而非「刻意排除」）。
本轮实测 12 same / 2 diff / 23 src-only，一测便知。

**根因形态**：产物是某日构建的快照，之后源码持续演进，但**没有任何机制提醒重建**；打包配置是整包打入
⇒ 缺失只可能源于构建时点早于新增。孪生副本（dist/ 与部署点）**一起过期**——双副本 sha256 一致只能证明
「同一次旧构建」，不能证明「新」。

**修法（最小改动）**：① 重建产物（`uv build --wheel` / 对应构建命令）；② **回填全部落点**（哈希孪生
要双落点同换）；③ 终验三绿 = 校验和验证（RECORD N/N）+ **产物↔源码逐文件对账全 same** + 载体测试
（zip test / 镜像起容器）。

**附带判据**：**产物落在怪位置 ≠ 垃圾** —— 清理前先 grep 谁生成/谁引用它（本轮 wheel 躺在 Ghidra 安装根
目录是 `ghidra-mcp-setup.ps1:1049` 明示的**设计落点**（copy 目标），当垃圾清掉就断部署链）。

**同族**：模式 31（构建/部署**描述文件**是布局的过期快照 —— 本模式是**产物本体**过期）、模式 22（多副本
分裂）、「改源码 ≠ 生效产物」家族（模式 7/10）。

**证据**：2026-10-11 `ghidra_mcp_bridge-5.17.0-py3-none-any.whl`：RECORD 19/19 全绿、双副本 sha256
`fdf99212…` 一致，却缺 23 个后加模块（构建于 07-24，源码演进至 09-03）；重建后 14→37 模块、RECORD
42/42、对账 37/37、sha256 `c4d6a750…`。详见 reference.md 台账 2026-10-11 行。

### 模式 42：易变块坐在请求前缀头部 —— 一次重写烧掉整段缓存（churned ≈ 全上下文）

**症状**：会话请求成本/时延异常（"切个模型就变贵"/"缓存不生效"）；或无症状——雷是**潜在**的，只在
易变块被重写的那一刻引爆（/model 切换、日期翻转、目录更新、任何把该块改成新内容的"小改进"）。

**先定性**：用 `core/agent_runtime/prefix_churn.py` 三件套（`segment_messages` → `observe_prefix` →
`CacheRateCard`）对相邻请求做前缀对账：① 基线（纯追加）churned=0 是健康对照；② 对可疑段做**突变仿真**
（复制消息数组、改该段内容、再 observe）——`churned_tokens` 就是引爆一次的损失。注意 importlib 加载
该模块要先 `sys.modules[name] = module` 再 `exec_module`（dataclass(slots=True) 反射要查 sys.modules）。

**根因形态**：prompt 缓存只认**最长公共前缀**——易变内容（日期/模型名/pwd/env json、技能目录）若坐在
前缀头部（system 第 1~3 位），它一变，其后全部对话史在缓存视角全部作废，按 cache_write 1.25× 重付
（库计价模型下比无缓存全 miss 还贵：write×churned + miss×new 双计 ⇒ 2.08×）。同样两百 token 的内容，
放头部变更成本 ~50K、放尾部 ~200 —— **位置即代价，差 ~250×**。

**修法**：在**请求组装层**（不是存储层）把易变块搬到请求**尾部**——deepcode-cli 的落点是
`OpenAIMessageConverter.buildMessages`：循环中扣下 `meta.runtimeContext`（新标记）或含稳定 marker
（`# Local Workspace Environment`）的 system 消息（`isSummary`/`skillCatalog` **豁免**，防摘要引用了
marker 被误搬），统一在数组末尾追加。旧存档无标记 ⇒ marker 兜底识别。3 条回归测试钉死不变量
（尾置 / legacy marker / 摘要不误伤）。

**附带判据**：
- **优化项上墙前先量它的实现成本**：本例"每请求新鲜渲染易变块"（顺带修日期冻结）因 env 渲染要跑
  5+ 个子进程探针（Windows 100-300ms/次）被**实测否决**——尾置是纯结构收益，重渲染是把省的钱变成纯延迟。
- **好架构的静默证据也要写进结论**：基线 churned=0、sys0 纯静态（date/cwd 字样是工具文档不是数据）、
  catalog 同内容去重+尾部追加、压缩起点=第一条非 system 消息（头部永不压缩）——别只报雷不报安全面。
- **存储序 ≠ 请求序**：转录 jsonl 里易变块仍在第 1 位（存储不动），尾置发生在请求组装时；验证要看
  **真实请求载荷**（debug 日志的 `request.messages` roles 序列），不是看转录。

**同族**：模式 36（token 泄漏/目录堆积——同是请求体积账，本模式是请求**位置**账）、模式 41（时效
对账判据）、「存储序≠请求序」与「优化项要先量实现成本」为本模式新增判据。

**证据**：2026-10-11 会话 `185a65a8`（54K tokens/请求）：sys1 突变 churned=49,799、目录突变
churned=48,656、成本当量 112K vs 54K；修复后真实请求日志 roles=`[system, user, system(易变块)]`
尾置实锤，测试 402/392/0 败。详见 reference.md 台账 2026-10-11 D 线行。

---

### 模式 43：事件撤销队列计数不平衡 + 粘性抑制 ⇒ 目标 UI 100% 隐藏；「按住确认」只认 keyup = 误击必过

**症状**（2026-10-11，BrowserSkill/bsk 交还面板）：`request-help` 的「按住 0.6 秒交还控制权」面板被内容脚本的
capture-suppress 守护**永久隐藏**（用户只见一枚角标），且误击 <600ms 松开也立即交还；agent 侧无人类延迟
证据可分「秒回」与「真人交还」。三条缺陷叠加，防伪造交还门**形同虚设**，且全程零报错。

**根因形态**（三层，均静默）：
1. **事件撤销队列计数不平衡**：撤销 DOM 变更的 pending 计数只增不减（过滤分支吞掉 release、错误吞噬、
   定义自定义元素的回调里落进零态）⇒ 守护**粘性抑制**（`suppressUntil` 被构造为无限期）不断续期；再叠加
   「瞬态通知」归并窗口（20/200ms）竞态丢事件 ⇒ 目标面板 **100% 不可见**。
2. **结算只认 `keyup`**：「按住 ≥600ms」从未被检查，鼠标按下即松开 = 直接交还。
3. **无证据标签**：结果 note 没有 `[elapsed X.Xs]`，调用方无法核验人类延迟。

**修复要点**：冷却期豁免 `bypass_*` 且任何扩展消息不归队列（计数恒归零）；目标面板标记**不可压制** +
检查函数优先级提升；抑制态**钳上界**（4s）；hold-to-confirm = 按下开始计时、**keyup 时要求持有 ≥ 阈值才
结算**（中途松开只走半途进度不结算）+ 短暂移出容忍窗；结果带 `[elapsed X.Xs]` 证据标签。

**判据**：① 「UI 100% 隐藏且零报错」类故障靠**埋计数器**定位（释放队列长度 + 抑制态时长是否被构造成
无限期）；② 「按住确认」的 settle 时机必须是「按住 ≥ 阈值 **且** 松开」——只认 keyup / 只认 mousedown
都等于没有门；③ 人类延迟证据标签（elapsed）要在**使用层**设可疑线（`continued` + `[elapsed <3s]` ⇒ 复核），
标签本身可伪造、但伪造会留下秒回特征。

**2026-10-12 补记（门的可发现性）**：hold-to-confirm 上线当天即被真实用户绕过——单击被拒（val_2 的设计行为）被读成「按钮坏了」，用户按「取消」跳过交还。⇒ 新增判据④：**防误击门必须在按钮文案上自解释操作方式**（「按住 0.6 秒…」），hover tooltip 不算数；且 request-help 的 prompt 必须显式写「按住约 0.6 秒再松开」。修复 = 10 语言文案双落点（源 i18n JSON + 现役 dist 三个 bundle）同换 + 逐语种对账；**已知债**：0.6s 在 10 语种文案与 `HoldToConfirmButton` 600ms 常量处双源硬编码，改阈值需同步文案。

**同族**：模式 19/32（静默失败家族）、模式 26（门禁/裁剪层默认值语义）。
**证据**：`C:\deepcode\BrowserSkill-main\apps\extension\patch_requesthelp\`；val_1/val_2/val_3 三张截图 +
`outcome=continued note="[elapsed 154.9s]"`。详见 reference.md 台账 2026-10-11 bsk handoff 行。

---

### 模式 44：模型退化 noop 循环 —— 文本说「停止循环」、tool_calls 照发 `bash echo`，resume 重放必续命

**症状**：会话陷入固定节奏 —— assistant 文本写「停止空转，现在用 Read 工具…」，而同一条消息的
`messageParams.tool_calls` 却是两条 `bash echo *`（`description: "noop"`, `sideEffects: []`）；每轮数秒生成 +
~0.3s 工具往返，12 分钟 242 条（echo x×88 / echo y×87）。两次自动压缩、三次用户质问均不自愈；
`reasoning_content` 里模型自述 "I've been stuck in an infinite loop"，**发出的 tool_calls 照旧**。
`--resume` 该会话 = 把数百条退化历史重放进请求 ⇒ 立刻续命。

**根因**：生成层退化（计划文本与工具调用脱钩），**不是理解层** —— 别拿「它说它停止了」当证据；
harness 无 noop-loop 断路器，「模型说 A 发 B」没有任何门拦；历史 echo 模式 + 摘要里的「下一步用 Read」
句式在每次请求里重放，构成自我喂养。

**判据**：循环只能看 **tool_calls 序列**（连续 N 轮 assistant 的全部工具调用都是无副作用 echo/noop 即命中）；
文本内容不构成证据。

**修复**（会话级手术，零 API）：`scripts/repair_noop_loop_sessions.py <session.jsonl> [--dry-run]`
- 命中轮 = assistant 的**全部** tool_calls 都是 `echo*` + noop 描述；连同其 echo 结果一起打 `compacted=true`
  （请求构造 `filter(!m.compacted)` 即不再重放；用户/系统/摘要消息不动）；
- 幂等（重跑 0 命中）、先备份（`*.bak-<ts>-nooploop`）、临时文件回读校验后原子替换；
- **holder 检查拒绝编辑活会话**（探针排除自身调用链，见常见坑）。
- 实测：385 条 → 294 打标，live=8（4 系统 + P1a 真摘要 + 3 用户消息），悬空 tool_call=0；
  行为验证 `cd <会话 workspace> && deepcode -x --resume <id> -p "Reply with exactly OK"` → 46s 干净回 OK、
  新增条目零 tool_calls。

**防回潮**：① 用户对毒循环说「继续」= 续命燃料 —— 先 Ctrl-C 再跑修复脚本，别在循环会话里继续对话；
② harness 侧断路器是**已知缺口**（候选：请求构造前检测连续 noop 轮 → 注入系统告诫 / 中止会话），
属上游向改动，落地前靠本脚本兜底；③ 会话里出现「我停止循环了」+ 同款工具调用 → 立即按本模式处理。

---

### 模式 45：holder 便条写进自己持有的锁文件 —— Windows 强制锁吞掉读写 ⇒ `run_holder()` 恒空，同进程排队被判「session is being run by another process」

**症状**：Windows 上同进程的排队回合/steering 报 `session is being run by another process`，可持锁的
就是**同一个进程**；`run_holder()` 恒返回空串、报错里没有 holder 名。4 个 turn-queue/steering 测试在
上游与本地**全红**，**Linux CI 却全绿**。

**根因**：Windows `LockFileEx` 是**强制区域锁（mandatory）**——run 租约持有期间，锁文件经由**任何
其它句柄**（哪怕同一进程自己的）读/写都以锁冲突失败；holder 便条原来 `write_text()` 进锁文件
**内部**，Windows 上从没落盘（写被锁拒绝、`except OSError: pass` 静默吞掉），`run_holder()` 读同一
文件也被拒 ⇒ 空名。POSIX `flock` 只是**建议锁（advisory）**，同文件读写照常成功 ⇒ Linux CI 永远
复现不了——「CI 全绿 / Windows 必红」的平台差分。

**修复**（`3b31a5b9`，`core/sessions/store.py` +38/−12）：便条移到**无锁 sidecar**
`.running/<id>.holder`（新 `_run_holder_note()`）；`run_holder()` **先读 sidecar、回退锁文件正文**
（兼容修复前写在锁内的旧便条；锁空闲时回退可读）。回归
`test_run_holder_falls_back_to_a_note_inside_the_lock_file`（`tests/test_session_run_lease.py` +16）。

**防回潮**：① 持锁期间**永远别**经另一句柄读写锁文件本体——要存状态放 sidecar，强制锁不分同进程/
异进程；② 被 `except OSError: pass` 吞掉的写，**「写完」≠「写成功」**，别拿它当判据；③ 遇
「Windows 红 / Linux 绿」先问锁语义 mandatory 还是 advisory，别信「CI 全绿」跨平台成立。

---

### 模式 46：detached 服务没有 console ⇒ 后代 spawn 分配新可见 console ⇒ Windows Terminal 每 spawn 一弹

**症状**：CI harness 跑测全程 Windows Terminal 窗口持续闪烁（tests 腿一轮 59 次真实弹窗，winmon2 `EVT SHOW.*CASCADIA` 计数）；测试本身跑完，弹窗与任何测试红无关联。

**根因**：`subprocess.Popen(..., creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)` 启动的服务进程**完全没有 console**。此后它的任何 console 子进程——venv `python.exe` 启动器拉起真实解释器、automation 调度 spawn `exec_cli`、redirector 测试拉服务——都**拿不到可继承的 console**，Windows 只能给它分配**新的可见 console**；Win11 默认终端是 Windows Terminal（CASCADIA）⇒ 每次 spawn 弹一个新窗口。受控 A/B 钉死机制：`DETACHED_PROCESS` 父 = 1 弹窗，`CREATE_NO_WINDOW` 父 = 0 弹窗。

**修复**（`46509aa2`，`cli/service_cli.py` `_start_detached` + `tests/app_server/test_service.py`）：flag 换成 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`。**替换而非叠加**——MSDN 明言 DETACHED_PROCESS 在场时 CREATE_NO_WINDOW 被忽略。`CREATE_NO_WINDOW` 给服务一个**隐藏 console**，全部后代继承它 ⇒ 永不弹窗；服务仍在独立 console（不收启动方 Ctrl+C、启动方退出不影响服务）⇒ detach 语义保持。

**防回潮**：① 「窗口弹闪」类症状判据 = **谁 spawn 了没有可继承 console 的子进程**，修在根进程（给隐藏 console），别逐个 spawn 点打补丁；② 弹窗与测试红分开计账（`EVT SHOW.*CASCADIA` 基线差分），混在一起会把「测试红」误当弹窗回归；③ `DETACHED_PROCESS|CREATE_NO_WINDOW` 同时给没有意义，必须替换；④ 跨轮失败集对比先对齐 revision（本轮 116 红经父提交同树 A/B 定性为合并既有红，与本修复无关）。

### 模式 47：会话里存了一条**缺 `name` 的 tool_call** ⇒ 该会话每次请求都被 API 400/422 拒死，换模型也没用

**症状**：某一个会话 `--resume` 后**永远不回话**，`error.log` 里同一 sessionId 反复出
`400/422 ... missing field \`name\` at line 1 column NNNNNN`（列号 = 请求体偏移，恒指同一条消息）。
用户侧只见「转圈不动」；换模型（deepseek ⇄ 小米 mimo）**依旧不回**，而**其它会话完全正常**。

**根因**：会话 jsonl 里有一条 assistant 记录的 `messageParams.tool_calls[i].function.name` 是
`null`（缺 `name` 字段），且已经**持久化**；请求构造按原样回放 ⇒ 每次请求都带着同一条非法消息
打到 provider，对端 JSON 反序列化即拒（`missing field name`）。这是**落盘态中毒**，不是网络、
不是模型、不是上下文长度。

**关键负对照（第一步就做）**：跑一个**全新小会话** `deepcode -x -p "Reply with exactly OK"`。
- 新会话秒回 `OK` + 本会话报 `missing field name` ⇒ 落盘态中毒（模式 47），**别去查供应商**；
- 新会话也失败 ⇒ 才是供应商 / 网络问题，方向完全不同。
这一步花 30 秒，能把后面所有排查切到正确的那条线上。

**修复**：
① **先备份** `*.jsonl.bak-<ts>-badtoolcall`，并查 holder 确认没有进程正持有该会话；
② 判据用「`tool_calls` 与后续 `role=tool` 结果**逐条配平**」，**不数行数**：缺 `name` 的调用
   没有配对的 `role=tool` 结果（孤儿调用）⇒ **从该轮 `messageParams.tool_calls` 里摘掉这些坏
   条目**（摘空则整键移除），同时把 content 里残留的遗留 XML 工具调用（`<function>…`）截掉、
   换成纯文本说明；**该轮本身保留**（`reasoning_content` 仍可读）。
   ⚠ **别照抄模式 44 的 `compacted=true`**：那是整轮隐藏，对本模式同样能解毒，但代价更大；
   2026-10-22 实测端到端验证的是上面这种「只摘坏调用、留好轮」的手术；
③ **字节级**写回：临时文件 + 回读校验 + 原子替换，**保持原行尾（CRLF）** —— 见 2.9.21④，
   归一化行尾这类改动不会让任何测试变红；
④ 顺带核对会话引用的产物是否也被截断（本例 `F:/MATH/01-analysis/05_级数理论.ipynb` 同批丢失，
   已按 payload 重建 9336B / 11 cells 合法）。

**验证（三判据，缺一不算修好）**：
- **零新错误**：修复后 `error.log` 里该 sessionId **不再产生任何新条目**（旧的不动，只看新时间戳）；
- **干净回话**：`deepcode -x --resume <id> -p "Reply with exactly OK"` 回 `OK`、退出码 0，
  且新增的 assistant 记录 `tool_calls=0`；
- **全量配平**：审计整个会话 `tool_calls` 数 == `role=tool` 结果数，且 `nameless=[]`。

**防回潮**：
① **换模型不是这类故障的对策** —— 每条请求都重放同一条坏消息，与模型无关；判据一句话：
   「**新会话正常 + 本会话报 missing field**」即定位落盘态；
② `column NNNNNN` 是**请求体偏移**，可反查到具体哪条消息，别只记错误码；
③ **分账**：本例 400 消失后紧接着出现 `stream idle 60s`（小米 mimo 对大会话 60 秒不吐字）——
   那是**第二类**独立问题（供应商 / 上下文规模）。**错误类别变了 = 第一类已修好**，
   同类别持续才是没修好；把两类混进一本账会把「已修好」误判成「没修好」。

### 模式 48：飞书长连接「什么都没坏」但消息事件一条不来 —— 缺后台事件订阅/权限，服务端静默丢弃

**症状**：给飞书 bot 发消息没反应。全链路检查**每一样都健康**：
- `netstat` 里 ws `ESTABLISHED`、SDK keepalive pong 正常（连接是活的）；
- 用 tenant token 调 `GET /im/v1/messages?container_id_type=chat&...` 能查到用户刚发的消息
  （消息在服务端**确实存在**）；
- 发送者 open_id 在 `FEISHU_OPEN_IDS` 白名单里；
- bridge 代码 `_on_message` 注册无误（`register_p2_im_message_receive_v1`）；
但日志里 `im.message.receive_v1` **一条都没推到**——零报错、零警告、零事件。飞书对
缺订阅/缺权限的 p2p 消息事件是**服务端静默丢弃**：不推、不报错、不留痕。

**决定性判别（双通道探针，一步定界，先做这个再读代码）**：
`card.action.trigger`（卡片按钮回调）与 `im.message.receive_v1`（消息事件）是飞书长连接上
**互相独立的两个订阅**。发一张带按钮的诊断卡片给用户，让用户「点按钮 + 发一条文字」：
- **按钮回调到、文字事件不到** ⇒ 飞书侧没推消息事件 → 后台缺订阅/权限/没发版（本模式），
  **代码无罪**，别去改 bridge；
- **两者都不到** ⇒ 先查长连接整体（握手失败 / 被残留实例抢投递，见防回潮①）；
- **两者都到** ⇒ 才是 bridge 代码问题（allowlist / handler），回去读代码。
本例实测：按钮回调 3 次全到、`Test` 文字 0 次 ⇒ 直接定位后台配置。

**修复**（全在 open.feishu.cn 开放平台后台，**API 读不到**——`application:application:self_manage`
等 scope 对自建应用全部 99991672 拒绝，别在 API 上耗时间）：
1. 「事件与回调」→ 添加事件 `im.message.receive_v1`（接收消息）；
2. 「权限管理」开通 `im:message.p2p_msg:readonly`（读取用户发给机器人的单聊消息）；
3. 确认「订阅方式」= 长连接（WebSocket，不是将事件 URL）；
4. **「版本管理与发布」→ 创建版本 → 发布**（最容易漏的一步：改完配置不发版 = 不生效）；
5. 可用范围包含目标用户。

**验证（端到端三段，缺一不算通）**：
- **收**：bridge 日志出现 `feishu-approver: message from=ou_... chat=oc_... text=<命令>`；
- **处理**：同进程日志出现 `feishu-remote: command=<解析出的命令> ...`；
- **回**：会话里 bot 发出回复（API 查最新消息可见 sender=app_id 的回复，或用户目视确认）。
本例终验：用户发 `状态` ⇒ 18:20:52 收 + command=status，18:20:54 bot 回
「工作区：C:\deepcode / 会话线程：（未创建）/ 跟踪中的任务：0 个」。
只看到「事件到了」不算修好——事件到了 bridge 还可能死在白名单/handler/发送三处任一。

**防回潮**：
① **唯一消费位铁律**：飞书对同一 app 的多条长连接只投递给**其中一条**。诊断探针与正式
   bridge 不许同时活着，换回正式 bridge 前先杀净探针并复核进程列表（venv `python.exe` 是
   shim+真实解释器**两 PID 一对**=一个实例，别误判成多实例）；杀进程一律 PowerShell
   `Get-CimInstance Win32_Process | ... | Stop-Process -Force`（git-bash 会把 `taskkill /PID`
   的 `/PID` 转义坏）。
② **探针自身要能自证活着**：DEBUG 探针必须自带独立 FileHandler 落盘 + faulthandler +
   `sys.excepthook` + handler 包 try/except + 自动重连循环。本例首版探针 12 分钟无痕
   exit 1（无 traceback）差点把「探针死了」误判成「飞书没推」——**探针静默死亡会伪装成
   目标故障**，与模式 31「观察者瞎了却报绿」同族。
③ 后台配置改动**必须发版**才生效；「改好了」≠「生效了」，判据是重新发消息看事件是否推到。

### 模式 49：计划任务 `RestartOnFailure`「测不到重启」≠ 自启失效 —— 外部强杀会伪造出「自启坏了」的假象

**症状**：验证 feishu_approver（或任何 Windows 计划任务常驻服务）的「崩溃自启」时，
用外部 `Stop-Process -Force` 杀掉进程、等一两个 `RestartInterval`（如 `PT1M`）观察，
**零重启**、进程数归零 —— 看起来像 `RestartOnFailure` 失效。

**根因（方法错误，不是配置错误）**：外部强杀杀掉的只是任务的 **Exec 子进程**
（`pythonw.exe`），Task Scheduler 认为该任务实例**仍在运行**、从未进入失败终态，
`RestartOnFailure` **压根不被触发**。用「杀子进程」去测「任务级失败重启」，观测路径
绕开了失败语义，必然得到「零重启」的假象。

**真实配置证据**（用 `Start-Process schtasks.exe -ArgumentList '/query','/tn',...,'/xml','ONE'`
导出 XML，别用 `Stop-Process`/进程数推断）：
```xml
<RestartOnFailure><Count>10</Count><Interval>PT1M</Interval></RestartOnFailure>
<StartWhenAvailable>true</StartWhenAvailable>
<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
```
配置完全正确 —— 「配置对」与「测不到重启」并不矛盾，因为强杀这条路径绕开了失败语义。

**两种真实退出路径的分野**（读 `__main__.py` 的 `_amain()` 拿到，别猜）：
- **配置错误**（`load_settings()` 抛 `ValueError` → `return 2`）：**启动即退、不重试**。
  `Start-ScheduledTask` 干净实测 130s 内 delta=+1、`LastTaskResult=2` —— 还没跑起来就退，
  Scheduler 视为一次性失败。
- **运行期崩溃**（`bridge.run()` 抛异常 → `return 1`）：这**才是 `RestartOnFailure`
  针对的失败**。要验证自启必须走这条路径（让任务**自己**从内部异常退出）。

**进程内无兜底**：`lark.ws.Client` 跑在 `threading.Thread(daemon=True)` 里（`_ws.start`），
全 bridge 无进程内 `while` 重连循环；主 `run()` 一旦 `return 1` 退出，daemon 线程随之销毁
⇒ 进程全灭。**自启唯一落点就是 Task Scheduler 的 `RestartOnFailure`**（进程内不会自救）。

**防回潮三条纪律**：
① 测「崩溃自愈」必须让任务**自己**进失败终态（从任务内部异常退出），外部 `Stop-Process`
   强杀测不出 `RestartOnFailure`，只会伪造「失效」假象；
② `RestartOnFailure` 不重试「启动即退」（配置错误），只重试「跑起来后崩」—— 这两类要分开
   验证，别拿配置错误的成功退出去证明自启坏了；
③ 唯二可信判据是 `task.LastTaskResult`（实测见 2 / 0xFFFFFFFF）+ 导出 XML，**别信进程数**
  （外部强杀会把进程清零但任务仍「运行中」）。

**2026-11-01 扩展（模式 49 实战第二例：部署重启配方 + 孤儿进程 + MSYS 参数吞噬）**：
- **任务在 `\DeepCode\` 路径下**：裸 `-TaskName feishu-approver` 的 `Start/Stop-ScheduledTask`
  报 0x80070002（文案「系统找不到指定的文件」指**任务定义路径**，误导）——必须带
  `-TaskPath '\DeepCode\'`（2.9.44 已记一例，本轮再次实证）。
- **MSYS/git-bash 吞 `/参数`**：`schtasks /end`、`schtasks /delete` 的 `/end` 被 MSYS 转成
  `C:/Program Files/Git/end`（同族于 2.9.42 的 `/PID` 转义坏）——计划任务操作一律走
  PowerShell cmdlet（`Stop/Start-ScheduledTask`、`Get-ScheduledTaskInfo`）；多步逻辑写
  `.ps1` 文件执行，别在 bash 单行里拼。
- **杀父留孤**：杀父 `pythonw.exe`（或 Stop-ScheduledTask）后，手动 spawn 的子进程对可能
  存活并继续占住飞书 ws 消费位（本轮 30672 被杀后孤儿 33480 存活实证）——重启前必须
  psutil 按 cmdline 遍历清场 0 残留再 Start，否则新实例起不来或双消费者抢事件。
- **部署后验证新判据**：启动日志出现 `approval-bridge: starting … pid=<新pid>` +
  `bridge started pid=<新pid>`（2026-11-01 起带启动锚点，上游 PR #292）；此后飞书侧直接发
  `/diag` 让 bot 自报状态（diag.py 聚合 settings/env 摘要 + 进程拓扑 + 日志尾部 + 任务计划
  状态回卡片），不再需要本机手工探针——模式 48 的「双通道探针」降级为 `/diag` 不可达时的兜底。

### 模式 50：常驻 RPC 客户端断连后无自愈 ⇒「进程活着但服务聋了」的僵尸 —— 只有 NOT_CONNECTED 可安全重连+单次重试

**症状**：手机端给审批 bot 发消息 → 无声窗口后报 `NOT_CONNECTED`，或笼统的「发消息没反应」。
服务进程**活着**、计划任务 `Running`、飞书 ws 长连接正常（事件照常收到、日志有 `message from=...`），
但每条命令都失败，日志里只有一条 `feishu-remote: command failed` + `app_server.errors.RpcError:
Service disconnected; request was not sent`。

**根因（僵尸，不是进程崩溃）**：feishu_approver 的飞书事件通道（`lark.ws.Client` 长连接）与
app_server 控制通道（RPC client）是**两条独立连接**。app_server 侧断连后，旧 `_rpc_request`
直通无任何 NOT_CONNECTED 处理，`RpcError` 一路抛穿到 `remote.handle_message` 被兜底捕获
（只记一条 "command failed" 日志）⇒ **进程不死、连接不重建，此后每条命令 100% 失败**。
注意：错误被兜底捕获 ≠ 服务还活着 ——「进程活着」证明不了「连接活着」。

**修复（`bridge.py` `_rpc_request` + `_reconnect_rpc`）**：
- `_rpc_request` 捕 `RpcError` 后按 `stable_code` 分流：仅 `NOT_CONNECTED`（语义 = 请求
  **provably 未离开本进程**）走重连；`RESULT_UNKNOWN`/应用错误**原样上抛**——请求可能已发出，
  盲目重试会重复执行审批类副作用（approve）。
- 重连 + 重试**恰好一次**（无循环）；二次再断就让它抛出去。
- `_reconnect_rpc(dead)` 用 `asyncio.Lock` 折叠并发失败：进锁后 `if self._rpc is not dead:
  return` —— **identity 比较**（别的 waiter 已重建好，直接重试即可），不是健康标记轮询。
- 重连后的补账（`reconcile_tracked_turns` + `_sweep_pending`，均幂等）必须放**锁外**执行：
  sweep 自身会发 RPC，可能重入 `_reconnect_rpc`，而 `asyncio.Lock` **不可重入**。

**验证**：`tests/test_feishu_approver.py` 11 passed，含 self-healing 段三条不变量：
NOT_CONNECTED 重连后重试一次 / RESULT_UNKNOWN 不重试 / 并发失败折叠为单次重建。

**重启纪律（部署这类修复必踩的三件）**：
① Python 不热载：修复文件 mtime（12:30）> 运行进程启动时间（11:16）⇒ 必须重启才生效；
② 进程对计数：venv shim `python.exe`/`pythonw.exe` + 真解释器 = **2 PID 一对** = 一个实例；
   重启前要杀光「任务拉起的进程对」+「孤儿手动进程对」。`Get-ScheduledTask -TaskName` 按名
   解析没问题，但 `Start-ScheduledTask`/`Get-ScheduledTaskInfo` **不带 `-TaskPath "\DeepCode\"`**
   就报 0x80070002——报错文案「系统找不到指定的文件」指的是任务定义路径，极具误导性；
③ `LastTaskResult=267009`（0x41301 `SCHED_S_TASK_RUNNING`）是**正常运行码不是错误**；
   可信证据链 = `LastRunTime` 新鲜度 + 日志 `Starting`/`connected to app_server` 行，不是进程数。

### 模式 51：lark-oapi SDK 静默丢弃 CARD 帧 —— 审批按钮点了报 200340「出错了，请稍后重试」

**症状**：飞书长连接正常、命令链路正常（模式 50 修复后），但手机上点审批卡片的 APPROVE/BTN 按钮，
飞书客户端显示「出错了，请稍后重试」（error 200340）。bridge 日志**零记录**（handler 从未被调用）。
约 3 秒超时后客户端报错。

**根因（lark-oapi SDK bug，非 bridge 代码错）**：lark-oapi v1.7.5 `ws/client.py` 的
`_handle_data_frame` 对 `MessageType.CARD` 帧**直接 return**——不派发到已注册的 handler、
不构造 Response 帧写回。飞书客户端发出 CARD 帧后等待 response，3 秒超时即报 200340。
上游 issue：larksuite/oapi-sdk-python#126。

**判别铁证**：`ws/client.py` 里 `_handle_data_frame` 的 CARD 分支只有一个 `return`，
而 EVENT 分支有完整的 handler 派发 + `_write_message` 响应写回。日志里能看到 ws 收到帧
但 bridge handler 从未触发 = SDK 在 `_handle_data_frame` 之前就丢弃了。

**修复（`bridge.py` `_patch_lark_card_frames`）**：
- monkey-patch **实例级** `_handle_data_frame`（不动类级，不影响其他实例）。
- CARD 帧走 `_do_without_validation(pl)` 派发 handler → 构造 `Response(code=200)` →
  handler 返回值 base64 编码写入 `resp.data` → `frame.payload = JSON.marshal(resp).encode(UTF_8)` →
  `_write_message(frame.SerializeToString())`。
- 非 CARD 帧 delegate 到 original（EVENT 帧路径不受影响）。
- 多帧 combine（`sum_ > 1` 时用 `ws_client._combine`）与 EVENT 帧路径完全一致。
- 接线在 `_start_feishu` 里 try/except 包裹——patch 失败不阻断 bridge 启动（防御性降级）。

**验证**：`tests/test_feishu_card_patch.py` 8 cases：CARD 帧路由到 handler / response content 正确 /
handler 异常 → 500 / EVENT 帧 delegate 到 original / 多帧 combine / patch 幂等性。
部署重启后日志确认 `CARD frame patch applied`，用户手机复测 APPROVE 成功（「跑通了」）。

**教训**：
① SDK 静默丢帧比抛异常更难查——零日志零报错，唯一症状是客户端超时；判据 = handler 从未被调用 + ws 收到帧。
② monkey-patch 实例级属性是修 SDK bug 的安全模式：不影响其他实例、可做幂等守卫（`if already patched: return`）。
③ response 帧必须写回——只派发 handler 不写 response，客户端仍然超时（飞书协议要求每帧有应答）。

### 模式 52：中央敏感路径 denylist 的**值形状盲区** —— `file:` URL 形态参数整类绕过路径检查

**症状**：FULL_AUTO 模式下 `web_fetch(url="file:///C:/Users/<u>/.ssh/id_rsa")` 竟被放行——
中央敏感路径 denylist（26 个凭据 pattern：id_rsa/id_ed25519/.ssh/.aws/credentials/.env 等）
没有拦下这条读本地敏感文件的请求。2026-10-30 paper-radar 周扫描 L3 路径边界复查时命中
真实向量（此前审计只覆盖路径形态，从未试过 URL 形态）。

**根因（双层盲区，都在 `core/harness/permissions.py`）**：
- 路径型工具参数的提取靠**键名**：`_PATH_KEY = {path, file, dir, folder, root, source, src,
  dest, dst, target, location, cwd}`——`url` 不在其中 ⇒ fetch 类工具的参数整类不提取。
- `_normalize_path` 不剥 `file:` scheme ⇒ `Path("file:///C:/…")` 被当成 cwd 相对字面量
  （字符串以 `file:` 开头，不含敏感 token）⇒ 26 个凭据 pattern 一个都不命中。

**判别铁证**：denylist 函数本身有测试且全绿——测试用例全是裸路径形态（`path="/…/.ssh/id_rsa"`），
没有一条 URL 形态 ⇒ 测试覆盖的是「键名维度」，值形状维度从未进入过测试集。

**修复（值形状嗅探，刻意不动 `_PATH_KEY`）**：
- 任何键下以 `file:` 开头的字符串都当路径检查（value-shape sniffing）。
- **刻意不给 `_PATH_KEY` 加 `url`**：fnmatch 的 `*` 跨路径分隔符 ⇒ `https://example.com/docs/.env`
  会被 `*.env` 误拒——朴素方案被实测证伪后才选的嗅探方案。
- `_strip_file_scheme`：urlparse 取 path + `unquote`（防 `%69d_rsa` 百分号编码绕过）+
  非本地 netloc（`file://host/…`）转 UNC 路径 + Windows 盘符形态（`file:///C:/…` → `C:\…`）。

**验证**：7 条回归测试成对——正对照（file:///id_rsa、file://host/share、百分号编码、
Windows 盘符全部 DENY）+ 负对照（`https://example.com/.env` 文档链接仍放行）。
处置记录落 paper-radar `2026-10-30-l3-path-boundary-review.md`。

**教训**：
① **边界检查的词汇表（键名集合）就是它的盲区地图**——键名维度之外还有**值形状（scheme）**
   这个独立判据维度；审计时两个维度要分别枚举。
② 改词汇表前先证伪朴素方案（加 `url` 键）的误伤面——「更宽的键名集合」在 fnmatch 下有
   跨分隔符误伤，实测才知道。
③ 安全规则的回归必须**正负对照成对**（放行面 + 拦截面）——只测拦截面会把误拒当「更安全」
   漏进主干。

---

### 模式 53：`provider.active` 写了、`providers.<name>` 目录没写 ⇒ `providerActive=false` ⇒ baseURL 静默落回 `env.BASE_URL` ⇒ 模型名跨供应商错配 400

**症状**：`deepcode --resume <id>` 与**新会话**都报
`HTTP 400: The supported API model names are deepseek-flash, deepseek-v4-pro, but you passed mimo-v2.6-pro`；
会话 jsonl 健康（模式 47 排除），且**在 `C:\deepcode` 目录下开新会话一切正常** —— 换目录才复现的 400。

**根因（三段链，全在运行时 bundle idx 2418140~2418310）**：
- `providersMap = {...user.settings.provider?.providers, ...project.settings.provider?.providers}`
  —— `/model` 菜单的写入路径（idx 2418247）**只写 `provider.active = "xiaomi"`，从不写 `providers.xiaomi` 目录**；
- `providerActive = !!(activeProviderName && activeProviderCfg && (activeProviderCfg.apiBase || apiKey))`
  —— 目录缺失 ⇒ `providerActive=false`，**且没有任何报错**；
- baseURL 优先级是**条件双向**的：`providerActive=true` 时 `activeProviderCfg.apiBase` 压过 `env.BASE_URL`；
  `false` 时 `env.BASE_URL`（settings.env + 进程 env 都有 `https://api.deepseek.com`）压过一切
  ⇒ model（mimo）打 DeepSeek 端点 ⇒ 400 模型名不匹配。
- 项目级 `C:\deepcode\.deepcode\settings.json` 有完整 providers 目录 ⇒ 该目录下 `providerActive=true` 正常 —— 这就是「换目录才复现」的全部原因。

**判别铁证（同机同配置、只变 cwd 的负对照）**：home 目录 `-x -p` = 400，`C:\deepcode` 下同命令 = OK。
这一步把「全局配置错配」与「会话落盘态中毒」（模式 47）切开 —— 两个症状都是「400 且新会话也挂」，
但模式 47 换新会话就好，本模式**换目录**才好。

**修复**：用户级 `~/.deepcode/settings.json` 补 `provider.providers.xiaomi`
（`type: openai` + `apiBase: https://token-plan-cn.xiaomimimo.com/v1` +
`apiKey: ${XIAOMI_TOKEN_PLAN_CN_API_KEY}` + models 两条），改前备份
`settings.json.bak-20261103-pre-xiaomi-provider`。**不改 CLI**（写入缺口是上游行为，用户级目录补齐即绕过）。

**验证**：修复前 home=400 / C:\deepcode=OK（负对照）；修复后三腿全绿 —— home 新会话回 `OK`、
`--resume e7ab322c` 回 `OK`、`--resume 232f43c4` rc=0。

**教训**：
① **「选择 provider」与「配置 provider」是两份状态** —— `active` 名字本身不触发 `providerActive`，
   必须有 `providers.<name>` 目录条目（apiBase/apiKey 任一）；写一半 = 静默 fallback 到 env 端点，
   而 env 端点是另一个供应商 ⇒ **模型名与端点错配**，报错文案却只提模型名，不提 baseURL。
② **「换 X 才复现」是负对照信号** —— 换目录复现 ⇒ 查 settings 合并链（user vs project 覆盖）；
   换新会话消失 ⇒ 查落盘态（模式 47）。症状先分类到「什么变量让它出现/消失」，再进代码。
③ `env.BASE_URL` 是 **mode-9 家族地雷**：它在 `providerActive=false` 时是最后兜底，
   于是任何让 `providerActive` 意外变 false 的配置缺口，都会被它**静默接管**成另一个供应商。

---

### 模式 54：rebase 把旧 hunk「丢了」≠ 丢了行为 —— 行为等价三步机械核验（cumulative compaction 核查案例）

**场景/症状**：核验计划里「旧分支 `bbaf52b`（session.ts:2003-2068，cumulative compaction：把历史摘要
join 进新摘要）rebase 到 `9acd60d` 后还在不在」。`git diff bbaf52b 9acd60d` 显示旧符号全没了
（`priorSummaryMessages`、`prior-compaction-summary`，5 处删除），而 `git diff origin/main 9acd60d --stat`
只有 7 行 —— 直觉结论是「rebase 把本地成果丢了，要恢复」。

**判别三步（机械可执行，不许停在 diff 观感上）**：
1. **把旧 hunk 翻译成不变量清单**（它承诺了什么行为，而不是它长什么样）：
   本例 ① 旧摘要必须被折进新摘要（累积/传递性）；② 被摘要覆盖的消息退休、不再重放；
   ③ 固定上下文（skillCatalog、非摘要 system）不参与压缩。
2. **在新基线里找保证同一不变量的行**：
   - `common/compaction.ts` `compactPrefixes`：`lastSummary` = 最后一条 `isSummary` 的下标，
     `if (end <= lastSummary || …) continue;` ⇒ 每个候选前缀**必然包含最后一条摘要**
     = 传递式累积（上游原生取代旧实现）；
   - `session.ts` commit 路径：`selectedIds` 标 `compacted: true` + 新摘要插 `firstSelectedId`（退休不变量）；
   - `isFixedContext = skillCatalog || (system && !isSummary)`（固定上下文不变量）。
   ⇒ **丢的是符号，不是行为**；旧 hunk 针对的旧路径本已被上游删除，rebase 正确地没带它 ——
   此时「恢复」反而会把旧补丁插回已不存在的路径，制造双实现。
3. **找钉住该不变量的测试并跑它**：
   `compaction.test.ts:158`（include old summaries）、`:287`（consolidates legacy system summaries）；
   实测 46/46 compaction 通过、全量 601 passed / 10 skipped ⇒ 行为在，结论闭环。

**同轮反面教材（断言空转）**：集成断言 `/compacted-summary/` 可以被**压缩 prompt 模板自己**匹配
（`prompt.ts:55` 插值 `SUMMARY_OPEN_TAG`）⇒ 压缩根本没发生也照样绿、对被测行为零信息量。
判据：断言必须先证明「**只有被测行为能产出它**」—— 拿断言字符串去 grep 非被测来源
（模板/常量/日志头），能被恒真匹配的断言不是证据（同族：marker 计数 ≠ 接线验证，2.9.27③）。

**附带观察（引用范围之外，未修）**：旧 commit 同批的 skill-catalog 退休（bbaf52b ~2075+，
**不在**被引用的 2003-2068 范围内）在新代码**没有对应物** —— 目录是固定上下文永不压缩，
只与最后一条目录去重（session.ts:1450-1461）；技能列表若在会话中途变化，理论上旧目录会累积。
属独立待观察项，不混进本次「要不要恢复」的结论（范围纪律：引用的行号范围要核对，
别让「范围内结论」越权覆盖范围外逻辑）。

**教训**：「diff 里没了」只证明**符号**没了，不证明**行为**没了。恢复任何「疑似丢失」的本地成果前，
必须先做行为等价三步（不变量清单 → 新基线锚点 → 钉住它的测试），否则会把已被上游原生实现
取代的旧补丁重新插回去；测试绿也要先排除断言空转 —— 恒真断言让「全绿」变成零信息。

---

### 模式 55：压缩 `retain` 尾部越冲 —— 可压前缀塌成几十 tok ⇒「Compaction did not reduce」永久卡死（0.5.0）

**场景/症状**：升级 `@vegamo/deepcode-cli` **0.5.0** 后长会话 `deepcode --resume 26eca206` 发不出消息，
每轮报 `Request failed: Compaction did not reduce the conversation size. The original conversation was kept.`。
会话 jsonl 健康（排除模式 47）、换模型无效、`sessions-index.json` 里多个会话 `failReason` 相同；
而 `deepcode -r <id> -x -p ...` **单轮重跑却正常回 OK**（假绿，见下）。

**根因**（0.5.0 重写压缩，代码从 `cli.js` 移入 `chunks/chunk-<hash>.js`）：
- `compactSessionOnce` → `compactPrefixes(messages, prices, retain)` 从尾部向前累计 token 直到 ≥ `retain`
  （`compactBudget`：`retain = floor(input × 0.16)`，256k 窗口 ≈ **35,840**）；
- 尾部若有一条巨大工具结果（10 万+ 字符），累计一次**越冲**到 7 万+，可压前缀只剩开头 1–2 条
  （实测 26eca206 剩 **2,304 tok**、58d0ea90 剩 **139 tok**）；
- 摘要生成后 “must reduce” 校验要求 `estimateTokens(next) < estimateTokens(context)`；
  摘要必然大于那几十 token ⇒ **永远失败**；
- 触发条件：`activeTokens`（= 真实 `total_tokens`，本项目 132k–145k）一旦 ≥ `autoCompactWindow`（128000）
  ⇒ 每轮先压缩再抛错，`failReason` 落盘，会话永久卡死。

**假绿陷阱（最容易误判的一步）**：`-x` 每个进程都没有 `requestUsageAnchors`，
`measureRequest` 退化为估算（比 provider 真实 prompt 低约 50%）⇒ 压缩根本不触发、看起来完全正常；
TUI 同进程第二轮 anchor = 真实 usage 才复发。判据只能是「**同一进程连发两轮**」或
「**临时压小 `autoCompactWindow` 强制走压缩路径**」（同 2.9.23 夹具纪律：只跑一次普通请求不算验证）。

**修法**（`.mr/patch-compact-20261104.cjs`，按锚点扫描所有 `chunks/chunk-*.js`，
不写死文件名、自带幂等守卫）：
1. **预判**：`compactPrefixes` 后若最大可压前缀 < 4,096 tok，直接 `retain = 0` 重算；
2. **兜底**：`!reduced` 且 `retain > 0` 时 `retain = 0` 重试一次，再失败才抛错。

**验证（本轮实测）**：项目 `.deepcode/settings.json` 的 `autoCompactWindow` 临时压到 60000
（阈值 = `min(configured, input-output)`），`deepcode -r 26eca206 -x -p ...`：
live 消息 **37 → 10**、字符 **215,928 → 40,442**、新摘要 1 条、无报错；恢复 128000 后再跑正常应答。
原件备份 `.mr/backups-20261104/`（包目录内的 `.bak` 仅供即时回滚，`npm i -g` 会清掉）。

**教训**：
- **压缩的 retain/threshold 是容量假设**：按窗口百分比算出的绝对值，遇到单条巨消息会越冲；
  任何「保留 N 再丢弃其余」的算法都必须有「可丢弃量下限」或降级重试，否则在校验式压缩下会 100% 失败。
- **单轮 CLI 测试可能系统性假绿**：in-process anchor 只在多轮/长进程里建立；
  验证会话级问题必须复刻真实进程生命周期，不能拿一次 `-x` 收工。
- **升级后先按锚点数符号，别照抄旧补丁清单**：0.5.0 起代码在哈希命名的 chunk 里，
  旧 v040 / compact-20260919 / skillcatalog 补丁全部失效且已被上游原生实现取代；
  补丁脚本应扫描锚点而非文件名（同族 2.9.26② / 2.9.27①）。

**2026-11-11 补充（第二根因：阈值低于「不可压缩底座」⇒ 误触发且压不动，配置级修复，与 retain 越冲互补）**：
报「Compaction did not reduce」时**先分野两个根因**：① **阈值低于底座**（配置问题）—— `threshold = min(autoCompactWindow, input−output)` 已 ≤ 不可压缩底座（`isFixedContext` = system+skillCatalog 消息 + `getTools` 工具 schema 的 tokens），压缩注定压不动 ⇒ 抬阈值；② **retain 尾部越冲**（本文上面的机制）⇒ 仅当底座 < 阈值才查。判据 = 用 Python 把 `compactBudget`/`compactPrefixes`/归约在真实会话上复算（不打真 LLM），看 `keepFrom`/`ends`/`selected`/`reduced` 落点。
本例（9057e31c）= ①：`mimo-v2.6-pro` 不在 `DEEPSEEK_V4_MODELS` ⇒ `getDefaultContextWindow` 默认 262144（真实 1M）+ 项目 `.deepcode/settings.json` 设了 `autoCompactWindow: 128000` ⇒ threshold=128K ≤ 底座（fixed 51K + tools ~38K ≈ 89K）+ 可压历史 ⇒ 每轮触发压缩又压不动。修 = **配置级（非侵入，补本文 bundle 补丁）**：`.deepcode/settings.json` 设 `contextWindow: 1048576` + `autoCompactWindow: 838860`（备份 `.bak-20261111-pre-compactfix`）⇒ threshold=838K >> activeTokens。验证 = feedback loop 全区间 `needsCompaction=false`（工具 27K–120K）+ `deepcode -x --resume 9057e31c -p "Reply with exactly OK"`（cwd=`C:\deepcode`）rc=0 回 OK；假绿陷阱不适用（838K vs activeTokens 3–6× 余量）。
**教训**：压缩/预算故障**先读 settings 三层**（`env.CONTEXT_WINDOW`→project→user→`getDefaultContextWindow`；`autoCompactWindow` 的 project override 优先于默认）**再算阈值**，配置是真相源；非 V4 模型窗口默认 262144 常低估真实窗口。

---

### 模式 56：model 与 provider.active 双状态漂移 —— 请求时无 model→provider 归属查表 ⇒ 模型名跨供应商 400/404

**症状**：换模型或指定非 active 供应商的模型执行任务即失败——`model=gpt-oss:20b` + `provider.active=xiaomi` 请求小米端点报 `400 Unsupported model gpt-oss:20b`；反向 `mimo-v2.6-flash` 打非小米端点报 `404 model not found`（error.log 02:44–02:47 ×6，含 compactSessionOnce 压缩路径）。会话级表现：模型宣告要拉取 open PR 列表但零 tool_calls，文本收尾提前结束任务（19d6f369）。

**根因**：`resolveSettingsSources()` 里 `model`（project > user > env.MODEL > project.env.MODEL > user.env.MODEL）与 `baseURL`/`activeProviderName`（project.provider.active > user.provider.active）是两条独立解析链，请求时没有「model 归属哪个 provider」的查表——两值可任意漂移，模型名被发到不认识它的端点。报错只暴露模型名、不暴露端点，极易误判成「模型没装」。

**判别（正负对照，先于动代码）**：
1. 同一份 settings（`gpt-oss:20b` + `active=xiaomi`）→ `400 Unsupported model gpt-oss:20b`；
2. 只把 active 换成 `ollama`（model 不动）→ `OK`。翻转仅由 active 驱动 ⇒ 根因钉死在 provider 归属，不在模型名本身；
3. 反向：`mimo-v2.6-flash` 打非小米端点 → `404 model not found`。400 与 404 是同根因两面（端点对未知模型的措辞差异）。

**修复**（`packages/core/src/settings.ts`，marker `gptoss-patch-20261110`）——唯一归属调和（fail-open，不硬失败）：
- active 的 `models` 目录非空且不含已解析 `model` 时，扫描其他 provider 收集可用归属者（有 `apiBase` 或 `apiKey` 且 `models` 含该 model）；
- 恰好 1 个 → `activeProviderName` 切到它，`baseURL`/`providerApiKey` 随之派生；
- 0 个或多个（歧义）→ 保持 configured 原值；active 无 `models` 目录（bedrock/vertex）→ 永不切换。
- 落地验证四连：fresh 会话 / `repro_bad.json`（原 400 配置，现自动路由 OK）/ `repro_good.json` / `--resume 19d6f369` 全部 OK；另跑原任务形状 E2E（HKUDS PR 查询）10 分钟完整收尾。

**教训**：
- **正负对照先行**：400 与 404 是同一根因的两面，单看一侧会误判「模型未安装」；同配置只换 active 的翻转实验能在动代码前钉死归属错配。
- **调和语义要保守**：唯一归属才切，歧义/零归属保持原行为——避免把 fail-open 的可用性修复变成新的硬失败源。
- **esbuild 剥注释**：patch marker 在打包产物里 grep 不到是预期，落地核验 grep 代码标识符（`modelOwners`）。
- **resume 验证会改写会话文件**：19d6f369.jsonl 被验证轮追加，取证/复盘时注意现场已被测试改写。
- **配置修复不等于行为全修复**：会话最终轮 text-only 提前收尾疑为 gpt-oss 回合终止问题，不在本修复范围，留作残留观察。

---

### 模式 57：Ollama 模型根目录是 junction ⇒ 0.40.13 读不到任何 manifest ⇒ 本地模型全部「消失」+ 下拉 404

**症状**：DEEPCODE `/MODEL` 下拉选本地 `gpt-oss:20b` 立刻报
`Request failed: HTTP 404: model 'gpt-oss:20b' not found [type: not_found_error]`；
`ollama list` 是**空表**（`/api/tags` = `{"models":[]}`），而 `F:\MODELS\SMODELS` 下
40GB blobs + manifests 一个不少（含 13.8GB 的 gpt-oss:20b）。

**先读服务器自己怎么说**（别先猜「模型没下载」）：`%LOCALAPPDATA%\Ollama\server.log` 里
每个模型一行 `WARN manifest.go:1753 msg="bad manifest" name=registry.ollama.ai/library/<m>:<tag>
error="The system cannot find the path specified."` —— **全部模型同时中招** ⇒ 病在
「模型根目录」这一层，不在某个模型的文件上。

**根因（两段，都是「配置优先于代码」的形态）**：
1. `ollama app.exe`（GUI）把模型目录存在自己的 sqlite 里：
   `%LOCALAPPDATA%\Ollama\db.sqlite` → `settings.models`。它是 GUI 的**真相源**，
   启动时作为 `OLLAMA_MODELS` 传给子进程 `ollama.exe serve`，**压过用户环境变量**。
   本轮实测：用户环境变量 = `F:\MODELS\SMODELS`，而 server 启动日志打印
   `OLLAMA_MODELS:C:\SMODELS`（app 存储值）⇒ 只看 `env`/registry 会得出相反结论。
2. `C:\SMODELS` 是指向 `F:\MODELS\SMODELS` 的**目录 junction**（2026-10-18 建）。
   ollama **0.40.13** 对 junction 形态的模型根不可用：同二进制、同数据，只换路径字符串 ——
   `OLLAMA_MODELS=F:\MODELS\SMODELS` ⇒ 7 个模型全在；`OLLAMA_MODELS=C:\SMODELS`
   （以及现场新建的 `C:\SMODELS_JTEST` junction）⇒ 0 个模型 + 7 条 bad manifest。

**判别（两条命令，别急着重装/重拉 13.8GB）**：
```bash
grep -o "OLLAMA_MODELS:[^ ]*" "$LOCALAPPDATA/Ollama/server.log" | tail -1   # server 实际用的根
grep -c "bad manifest" "$LOCALAPPDATA/Ollama/server.log"                    # 全员命中 = 根目录层
```

**修复**：把 GUI 存储的模型目录改回**真实路径**（不是 junction），再重启 app：
1. 停 `ollama app.exe` / `ollama.exe`（GUI 退出时会回写 settings，必须先停）；
2. 备份 `db.sqlite` + `-wal` + `-shm`；
3. `UPDATE settings SET models='F:\MODELS\SMODELS' WHERE id=1`（sqlite3，读回断言）；
4. 重启 `ollama app.exe` ⇒ `server.log` 的 `OLLAMA_MODELS` 变真实路径、`bad manifest` 归零。

**验证三判据**：① `/api/tags` 列出 7 个模型（含 gpt-oss:20b）；② `POST /v1/chat/completions`
真回话（实测 prompt 72 / completion 41 tok，`/api/ps` 显示 size_vram 11.4GB、context_length 131072）；
③ DEEPCODE 端到端 `deepcode -x -p "Reply with exactly OK"` rc=0 回 `OK`。

**教训**：① 「模型没下载」是最贵的错误假设 —— 先读 `server.log` 的 manifest 警告，
`bad manifest` 全员命中 = 根目录层问题；② **GUI 的存储值是进程 env 的上游**：
`ollama app.exe` → `db.sqlite.settings.models` → 子进程 `OLLAMA_MODELS`，
只查 `env` 或 registry 会与现场相反（同族 2.9.24「配置字段 ≠ 生效开关」）；
③ **junction/软链不是等价路径**：给外部工具指模型/数据目录用真实盘符路径，
junction 只对部分工具透明；④ 升级会把「一直能用」的旧形态变成故障，判据 = 同二进制 + 同数据、
只换路径字符串的 A/B（本轮 server-1.log 旧会话 `OLLAMA_MODELS:F:` 正常 vs 今日 `C:` 全挂）。

### 模式 58：上游大版本升级 + 未提交 WIP 重放 —— 基线用拓扑判、冲突按意图裁、拼接伤用 ruff 抓

**症状/场景**：`git merge <上游tag>` 报十几处冲突；本地还有一批未提交 WIP 要叠回新基线。
两者混在一起做，会同时破坏升级正确性与本地成果，且**没有任何门禁会直接告诉你哪一步错了**。

#### ① 基线判定：用拓扑证据，不用分支名

```bash
git rev-parse --verify origin/HEAD            # 默认分支不一定是本地集成分支
git ls-tree -r --name-only main   | grep -c '^\.deepcode/'   # 0  → 纯上游镜像
git ls-tree -r --name-only master | grep -c '^\.deepcode/'   # 581 → 本地工作真身
git rev-list --left-right --count main...master               # 两侧差集
git rev-list --left-right --count upstream/main...main        # 0 0 → main 是镜像
```

本轮实测：`main` 与 `upstream/main` **0/0 完全一致**、`.deepcode` 文件 0 个；本地工作全在 `master`（581 个）。
⇒ **基线只能是 `master`**。凭"main 是主分支"的直觉会把 207 个上游提交合进错的树。

#### ② 判型：真 merge 还是 tag-to-tag 补丁

```bash
git merge-base --is-ancestor <旧tag> HEAD && echo TRUE_MERGE || echo PATCH_PATH
```

成立走 `git merge <新tag>`（真 merge，tag 成为祖先，下次 merge-base 自动正确）；
不成立才走 `git diff --binary <旧> <新> | git apply --3way` + 事后 `git merge -s ours <新tag>`。

#### ③ 冲突三分法（判据 = **同一 hunk 的意图被谁取代**，不是"谁更新"）

| 类型 | 判据 | 处理 |
|---|---|---|
| 上游重构 / **上游已发布同一功能** | 上游有同名 API 且更完整（有测试钉） | **取上游**，别硬留两份实现 |
| 双方独立追加 | 函数/字段名不重叠 | **全留**（但要过 ④ 的拼接检查） |
| 注释、格式、措辞 | 无语义差异 | 取上游，减少长期偏离 |

本轮 17 处里 5 组属第一类：goal 完成校验（WIP `resolve_completion` vs 上游 `GoalCompletionVerifier`）、
hooks trust（WIP `HookTrustStore` vs 上游 `ProjectHookApproval`）、presets 宽容解析（上游 fail-closed 更严）、
六档权限与 `file:` URL 修复、证词台账。取上游后仍要**把本地旧测试改成钉上游契约**（改断言而不是删测试）。

#### ④ "两侧全留"会拼出**拼接伤**——ruff 是唯一廉价探针

"both" 只是把两段文本拼起来，会产生**语法正确但语义重复/悬空**的代码。本轮实测 5 处：

- 重复的 `@dataclass` 类定义（`_SamplingLimit` / `AgentRunResult` 各两份）→ `F811`
- 重复的 spec 字段（`microcompact` 声明两次）→ ruff "Duplicate field definition"
- 重复的 import 块 → `I001`
- 悬空变量（`project_trusted_final` 在另一侧被删除）→ `F821`
- 悬空关键字参数（`verified=verified`，上游签名已无此参数）→ `F821`

```bash
python -m compileall -q <改过的文件>        # 语法
python -m ruff check --output-format=concise <改过的文件>   # F811/F821 才是真伤
```

**规矩：任何 `both` 决议之后必须跑一次 ruff，把 F 类清零再谈测试。**

#### ⑤ 两套"同向默认开启"的机制必须择一默认

上游 `no_progress_stop=True`（已发布契约）与本地新增的 `integration_step` 强制执行**都会停 run**，
同时默认开启时后者抢先，上游的 `stop_reason=no_progress` 断言全红。裁决：**新层改 opt-in**
（`useless_streak_threshold=None`），并在测试里钉住优先级（denylist 优先于 hook-ask 同理）。

#### ⑥ 既有红：用**同 revision 快照**证伪，别用直觉

```bash
git archive <base-branch> | tar -x -C /tmp/dc-base      # worktree 在 master 已检出时不可用
cd /tmp/dc-base && python -m pytest <同一批文件> -q       # 同一解释器、同一 cwd 语义
comm -13 <基线失败节点> <合并后失败节点>                    # 只看新增红
```

本轮实测：`test_hooks.py` 在基线与合并后**都是 36 failed，差集为空** ⇒ 与升级无关。
（Windows 上 `git worktree remove` 会 permission denied、`worktree add <path> master` 会因 master 已检出而失败 ⇒ archive 更稳。）

#### ⑦ pre-commit 在提交期的四类坑（全部踩过）

1. **Store stub**：钩子用 PATH 里的 `python`/`python3` ⇒ `exit code 9009` + "Python was not found"。
   提交前 `export PATH="<真实解释器目录>:$PATH"`，并 `python -V` 确认。
2. **管道吞退出码**：`git commit ... | tail -5; echo $?` 打印的是 **tail 的** `$?`。
   用 `git commit ... > log 2>&1; echo $?` 或 `${PIPESTATUS[0]}`。判断"提交到底有没有落"只认 `git log --oneline -1`。
3. **ruff-format 中止提交**：钩子改文件 ⇒ "files were modified by this hook" ⇒ **重新 `git add` 再提交**即过。
   merge 状态下还会撞 `Stashed changes conflicted with hook auto-fixes... Rolling back fixes`（机制性，不是门失败）：
   此时手工跑 `scan_secrets.py --staged` / `check_file_sizes.py` / `check_local_paths.py` 取证全绿，再 `git commit -n`
   并在提交信息里**披露为什么跳过钩子**。
4. **gitignore ≠ 不可暂存**：`.deepcode/skills` 在 `.gitignore` 里，但**已被跟踪**的文件仍会被 `git add` 暂存，
   与钩子的 stash 打架 ⇒ 提交前 `git restore --staged` 把它们移出。

#### ⑧ 三门真会被踩（本轮全踩）

| 门 | 触发形态 | 正解 |
|---|---|---|
| `check-file-sizes` | 改动让文件涨过 1200 行 | 记 `.size-allowlist` 并写明"先记录后拆"；**新写文件不要加** |
| `check-local-paths` | 取证文档里写了本机 worktree 路径 | 按既有惯例把**该文档**加入 `.local-paths-allowlist`（路径是它的主题） |
| `skill-audit` | "6 new violation(s)" | 别急着记 baseline：`--help` 一看是 6 个 skill **没登记 `INDEX.md`** ⇒ 登记它们才是正解 |

#### ⑨ lint 清账分两类，且 noqa 要"合并"不要"跳过"

- 机械项真改（`ValueError→TypeError`、`enumerate`、字典字面量、嵌套 `if` 合并、`check=False`）；
- 防御性宽泛捕获按仓库既有惯例（已 126 处）写 `# noqa: BLE001 - <理由>`；
- **陷阱**：该行可能已有 `# noqa: S110`，此时 ruff 仍报 `BLE001`——判断条件不能是"这行有 noqa 吗"，
  而是"noqa 列表里有没有这个 code"，否则会静默漏掉（本轮 8 处正是这么漏的）。

#### ⑩ 升级与 WIP 重放**必须拆两步**

先让升级**干净落地**（`stash` + 备份 patch 双兜底 + 提交），再单独重放 WIP。
本轮 WIP 与合并结果有 **53 处冲突 / 15 个文件**，靠"一次性合完"会同时破坏两边；
拆开后每步都能独立验证（本轮 WIP 重放后 207 passed，唯一红是与升级无关的既有项）。

#### ⑪ 测试形态漂移：ruff 不报，pytest 报

返回值形状变了（`str` → `_Refusal` 数据类）时，类型注解与断言不会自动跟随；
ruff 全绿但 3 个测试红。判据：**改公共返回形状时，先 grep 它的测试辅助函数**（本轮 `_check` 的返回注解 + 3 处比较）。

### 模式 59：跨层级 MCP 配置按**字段**深合并 —— 拼出「A 的命令 + B 的参数」的 Frankenstein 条目 ⇒ server 启动即退、宿主静默少一整片工具

**症状**：某个 MCP server 的工具有**整片消失**（会话里完全没有 `mcp__<name>__*`），而同一份配置里其它 server 全部正常；宿主**零报错**（工具面只是少了一块，模型自己都不知道）。手工用该 server 的 command 直接跑却完全正常 —— 于是极易误判成「这个 MCP 有问题」或「浏览器没装」。

**根因（三层，全部静默）**：
1. 配置分两层：`~/.deepcode/settings.json`（用户级）+ `./.deepcode/settings.json`（项目级）；宿主对 `mcpServers.<name>` 是**按字段深合并**，**不是**「项目级整条覆盖用户级」。
2. 本例：项目级只有 `command: <abs .cmd shim>`（无 args），用户级是 `command: npx` + `args: ["@playwright/mcp@latest"]` ⇒ 合并结果 = **项目级的 command + 用户级的 args**（两层都没写过这个组合）。
3. `.cmd` shim 只接受 0 个位置参数 ⇒ `error: too many arguments. Expected 0 arguments but got 1: @playwright/mcp@latest.` **rc=1 立即退出**，MCP 握手从未发生 ⇒ 宿主拿不到 `tools/list`，把这 24 个工具静默丢掉。

**判据（四步，机械可跑）**：
```bash
# ① 集合比对：配置里写了几个 server vs 会话里真有哪几个 mcp__ 前缀 —— 差集就是故障 server
#    （config: python -c "json.load(...)['mcpServers'].keys()"；session: 看工具清单/客户端可见前缀）
# ② 合并溯源：哪个字段来自哪一层
deepcode --doctor | grep "mcpServers.<name>"
#    PASS mcpServers.playwright.command: ... source: <项目级>
#    PASS mcpServers.playwright.args:    ... source: <用户级>   ← command/args 不同源 = 头号嫌疑
# ③ 用「合并后的形态」复现（不是用任一层单独的形态）
py -3 -c "...subprocess.run([shim, *args])..."   # 期望 rc!=0 + 参数错误原文
# ④ 生产级判据：宿主到底有没有 spawn 出它（同一观测方法做 A/B）
powershell -c "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | ? CommandLine -like '*playwright*'"
```
**⚠️ 第 ③ 步最容易自欺**：拿「项目级那一层单独的形态」跑通就宣布没事 = 正负对照做错。必须复刻**合并结果**。

**修法**：让两层**字段级一致**（不是只改一层）：`command` 与 `args` 在两层都写全（本例统一为 `<abs shim>` + `args: []`）。这样无论合并取哪一层、还是按字段拼，结果都合法。改前按既有惯例留 `.bak-<ts>-pre-<fix>`。

**验证（三层，缺一不算修好）**：
- 配置层：`deepcode --doctor` 该 server 的 `command`/`args` 都 PASS 且**同源**；JSON 可解析（用 `utf-8-sig` 读，防 BOM）。
- 协议层：手工 stdio 探针 `initialize` → `tools/list` → **真调一个工具**（本例 `browser_navigate` 拿到 `Page Title: Example Domain`），只握手不调工具等于只验了半个契约。
- 生产层：全新 CLI 进程跑一次，进程表里出现该 server 的 spawn（本例改前 **0** → 改后 **1**，**同一观测方法**）。

**落地**：MCP 链路在宿主**启动时 spawn 一次** ⇒ 改完必须**重启宿主/会话**；活会话里工具不会中途出现（模式 22 同款链路）。

**教训**：
1. **「某个 MCP server 工具全没了」先做前缀集合比对**，把「配置没写」「写了没合并对」「合并对了但进程起不来」「起来了但工具名不对」四层分开，别一上来读代码。
2. **两层配置的字段级合并会创造出两层都没写过的条目** —— 排查必须看「合并后」，`--doctor` 打印的 `source:` 就是现成的合并溯源器。
3. **「同一份配置里其它 server 都正常」不是「配置没问题」的证据**，恰恰是最好的共变量（本例唯一差异 = args 有无 + 跨层同源）。
4. 修这类问题**把两层都写全**，别指望合并语义；否则下次有人只改一层又复发。
5. 探针纪律两条：`Popen` 必须线程排空 stderr（2.9.21①），且**探针自己的开关不许转发给目标 CLI**（本轮第一版把 `--tools-only` 转发给 playwright-mcp，得到「启动即死」的假故障）。

- **某个 MCP server 的工具整片消失（其它都在）⇒ 先对账 `command`/`args` 的合并来源**（2026-11-20，模式 59）：`deepcode --doctor | grep mcpServers.<name>` 会打出每个字段的 `source:`；`command` 来自项目级而 `args` 来自用户级 = 拼出 Frankenstein 条目（本例 `.cmd` shim + `["@playwright/mcp@latest"]` ⇒ `error: too many arguments` rc=1），server 启动即退、宿主静默少 24 个工具。判据必须用**合并后的形态**复现，拿单层跑通不算对照；MCP 启动时 spawn ⇒ 改完要重启宿主。

### 模式 60：自检器自己先坏 —— 探针用错了宿主的启动形态，把两个健康 server 判成 DEAD

**症状**：给启动列表加 MCP 自检后，第一版全量探针报 `playwright` / `chrome-devtools` **DEAD**
（`'C:\Users\Raymond' 不是内部或外部命令` / `系统找不到指定的路径`），而同一时刻会话里
这两个 server 的工具（24 + 29 个）全在、宿主进程表也在跑。**假故障比漏报更贵**：它会让"自愈"去改
一份本来正确的配置，把观察者的 bug 写进生产。

**根因**：探针把 `.cmd` shim 交给 `Popen([...])` 的 **argv 列表**。Python 的 `list2cmdline` 会把内层
引号转义成 `\"`，`cmd /s` 再剥掉最外层引号 ⇒ 路径在空格处被切断。宿主真实形态是**单条命令行字符串**
（拿进程表逐字对照可见）：

```
"C:\WINDOWS\system32\cmd.exe" /d /s /c ""C:\...\playwright-mcp.cmd""
```

**判据/修法**：
- 探针**复刻宿主形态**：`.cmd/.bat` → raw command-line string + `executable=<COMSPEC>`；其余 → argv 直接
  spawn。**正负对照成对**：同一 shim 无参 → `ok`；带目标 server 会拒绝的参数 → 必须 `!= ok`。只有正向的
  探针无法证明它能看见故障类（同族 2.9.27 marker 计数 ≠ 接线验证）。
- 探针**自证**：结果要与**生产观测**对账（实测工具数 24/29 与实时会话一致），不能只信自己的绿色。
- **自愈必须证据门控**：替代形态自己握手通过才落盘；否则"修复"动作只会在配置里固化观察者的错。

**教训**：给基础设施写观察者，先证明**观察者与被观察者的调用形态一致**——否则你测的是自己的实现，不是生产。
同族：2.9.5（观察者自己瞎了却报绿）、模式 27/28（判据选错）。

## 常见坑



- **MCP 自检把两个健康 server 判成 DEAD ⇒ 先查探针的 spawn 形态**（2026-11-20，模式 60）：`.cmd`/`.bat` 走 `Popen([...])` 的 **argv 列表**时，Python 的 `list2cmdline` 会把内层引号转义成 `\"`，`cmd /s` 再剥掉最外层 ⇒ 含空格的路径被切断（实测 `'C:\Users\Raymond' 不是内部或外部命令`），而生产会话里那两个 server 的工具（24/29）全在。判据 = 探针结果必须与**生产观测**对账；修法 = 宿主同款**单条命令行字符串** `"<COMSPEC>" /d /s /c ""<shim>" <args>"` + `executable=COMSPEC`，并做**正负对照**（无参通过 / 带被拒参数必须失败），否则探针看不见它该看见的故障类。
- **`ollama list` 空表 / 本地模型全部 404 ⇒ 先看 `server.log` 的 `bad manifest`，再对账模型根目录**（2026-11-14，模式 57）：
  `ollama app.exe` 把模型目录存在 `%LOCALAPPDATA%\Ollama\db.sqlite` 的 `settings.models`，启动时作为
  `OLLAMA_MODELS` 传给 `ollama.exe serve` 并**压过用户环境变量**；该值是 **junction** 时（本例
  `C:\SMODELS` → `F:\MODELS\SMODELS`），ollama 0.40.13 对所有 manifest 报
  `The system cannot find the path specified` ⇒ `/api/tags` 空、下拉 404。判据 =
  `grep -o "OLLAMA_MODELS:[^ ]*" server.log` + `grep -c "bad manifest" server.log`；
  修复 = 停 app → 备份 db → 改 `settings.models` 为真实路径 → 重启，验证 `/api/tags` + 真补全 +
  `deepcode -x -p` 三级。**别急着重装或重拉模型**。
- **detached 启动（`DETACHED_PROCESS`）的进程没有 console ⇒ 后代每次 spawn 都弹一个新终端窗**
  （2026-10-18，模式 46）：venv `python.exe` 拉真实解释器等任何 console 子进程都拿不到可继承 console ⇒
  Windows 分配新可见 console（Win11 = WT 弹窗，harness tests 腿一轮 59 次）。修 = 根进程改 `CREATE_NO_WINDOW`
  （隐藏 console 全后代继承）；**不能叠加**（MSDN：DETACHED_PROCESS 在场时 CREATE_NO_WINDOW 被忽略）。

- **把状态/holder 便条写进自己持有的锁文件** → Windows `LockFileEx` 是**强制区域锁**：run 租约持有
  期间经任何其它句柄（哪怕同进程）读写该文件都以锁冲突失败，写又被 `except OSError: pass` 静默吞掉 ⇒
  内容**从没落盘**而零报错（`run_holder()` 恒空 ⇒ 同进程排队被判 "session is being run by another
  process"）；POSIX `flock` 只是**建议锁** ⇒ Linux CI 全绿看不见（见模式 45）。

- **`--resume` 后不回话、`error.log` 报 `missing field \`name\`` ⇒ 会话落盘态中毒**（2026-10-22，模式 47）：
  jsonl 里一条 assistant `tool_calls[i].function.name=null` 被持久化，请求逐字回放 ⇒ 该会话**每次**
  都被 400/422 拒死。**换模型没用**（每条请求重放同一条坏消息）。判据 = **新会话秒回 + 本会话报
  missing name** ⇒ 定位落盘态，别查供应商。修 = 备份后字节级**摘掉缺 `name` 的 tool_call** +
  清掉 content 里的 XML 残留 + 原子替换（保 CRLF），一条命令：
  `python scripts/repair_nameless_toolcall_sessions.py <session.jsonl> [--dry-run]`。
  验证三判据：error.log **零新条目** / `-p "Reply with exactly OK"` 回 `OK` rc=0 / `nameless=[]` 且
  `tool_calls` 与 `role=tool` 结果**配平**。
- **修复后错误「换了个样」≠「没修好」**（2026-10-22）：400/422 消失后转成 `stream idle 60s`
  是**换了第二类问题**（供应商 / 上下文规模），**类别变了就是第一类已修好**；把两类记进同一本账
  会把修复成功误判成失败。
- **飞书 bot「发消息没反应」但 ws 连着、消息服务端可查 ⇒ 先跑双通道判别，别急着读 bridge 代码**
  （2026-10-22，模式 48）：card.action.trigger（卡片回调）与 im.message.receive_v1（消息事件）
  是**互相独立的两个订阅**——按钮到、文字不到 ⇒ 飞书服务端静默丢弃消息事件，修在开放平台后台
  （「事件与回调」加 `im.message.receive_v1` + 权限 `im:message.p2p_msg:readonly` + **发版**，
  改配置不发版不生效），代码无罪；两者都到才查代码。飞书对同 app 多条长连接只投递其一 ⇒
  诊断探针与正式 bridge 不许并存（残留实例偷事件会伪装成「飞书没推」）。
- **`--resume <id>` 报 `No saved session found` 先查 cwd，不是查会话**：resume 按**当前工作目录**映射的
  project 目录（`~/.deepcode/projects/<cwd-slug>/`）找会话；从别的 workspace 跑就找不到（实测：DSH WORKSPACE
  下找不到，`cd C:\deepcode` 后立即恢复）。会话文件没丢。
- **进程探针会把观察者自己算成「持有者」**：DSH 的 runner `node.exe` 包装整条 pwsh 命令文本 ⇒ 你在探针里
  写下的 session id 字面量会出现在它 CommandLine 里（两次误报 pid 且查询时进程已退、清单为空）。判据：
  把字面量拆开/藏进 .ps1 再探（实测真 holder=0）；进程探针一律排除自身调用链。
- **模型自述「我不循环了」不是修复证据**（模式 44）：退化循环里文本与 tool_calls 脱钩，
  唯一判据是 tool_calls 序列。
- **防误击门（hold-to-confirm）不自解释 ⇒ 用户当故障并绕过**（2026-10-12）：按钮只写动作不写操作方式（缺「按住 X 秒」）时，单击被拒会被读成按钮坏了，用户转而按「取消」跳过交接仪式（任务其实已完成）。判据 = 用户报「点击无效」而 val_2 行为正常；修法 = 文案自解释 + request-help prompt 显式写「按住约 0.6 秒再松开」；另注：交还仪式 `outcome=cancelled` ≠ 任务失败，以页面实际结果为准。
- **SendKeys 敲出「模式：」这类乱串 → IME 全角标点**（2026-10-11）：PowerShell SendKeys 的 `:`/`(`/`)` 被 IME 改写成全角 ⇒ 宏里凡带标点的键串全部错位（`mode_str` 截断打印会现形）。判据 = 命令回显出现未预期全角字符；修法 = 键串避开标点或改纯点击。
- **UI 自动化焦点被「逐条 bash 命令的回显」抢走**（2026-10-11）：`SetForegroundWindow` 后下一条 bash 命令打印回显时终端重新拿焦点，随后点击落回终端自己窗口（截图像"点击没生效"）。判据 = 第一条命令正常、第二条点击目标窗口错位；修法 = **单 PowerShell 进程内原子执行整条宏链**（每步 sleep 分隔）+ activate 后短等。
- **扩展启用位在 `Secure Preferences`（HMAC 保护）不可手改**（2026-10-11）：改 `state=1` 会被 Chrome 校验**自动禁用并弹"已损坏"**；store 与 dev 副本同 extension id 还会抢先连同一守护。正解 = dev 通道 `--load-unpacked` + 改 `browser-signature` 换 id + 确保只有一个副本启用。
- **pnpm/rolldown 空 binding 目录：别删 node_modules**（2026-10-11）：`.pnpm/rolldown*/node_modules/rolldown/` 被掏空时的报错是 `Cannot find module .../index.js`（empty binding）；删 node_modules 会连带删刚装好的共享包。修法 = 把 npm tarball 解进该空目录即愈。
- **「我改过生效产物」≠「它能扛过升级」**（2026-10-07 实测，模式 7/10 的变体）：`/MODEL` 的小米子菜单是手工改进 0.4.0 bundle 的，
  **没写进任何重打脚本** ⇒ 升级清空包目录后重打清单只覆盖 SF/SC，小米**静默消失**且无人会想到去查（后端 provider/密钥全在、只是没入口）。
  判据只能问：**「重打清单（`.mr/*.cjs` + `new_dd_*.txt` 模板）里 grep 得到这个符号吗？」** —— grep 不到就是「一次性改动」，
  下次升级必丢。修法是**当场回流到模板/脚本（单源）**，而不是再补一个一次性脚本（那只是把丢失推迟一轮）。
- **整体替换生效产物前必做「重建等价性」diff**：`npm pack <pkg>@<ver>` 取 vanilla → 按文档顺序跑**全部**补丁 → `diff 现网 重建`，
  **差异必须只含本次新增**。多出任何 hunk = 存在未知手改，整体替换会把它一并抹掉（本轮恰好 9 hunk 全小米 ⇒ 才敢替换；
  若当时直接覆盖，丢掉的东西不会有人发现）。这条是「备份」之外的第二道保险：备份防丢，等价性 diff 防**未知丢失**。
- **marker 计数不是接线验证**：字符串在 ≠ 分支接上（`optionCount` / 派发 / items 三处都是字符串替换点，可以各改一半）。
  菜单/派发类改动的判据 = 把 bundle 里**发货的表达式**抽出来求值断言（`vm.runInNewContext`），并配**负断言**
  （本轮：ASR/TTS 模型不得进 chat 菜单）；计数还要**同口径**（`/XM-MODEL`=1 与既有 `/SF-MODEL`=1 用同一种数法，别拿 `grep -c` 的行数比 `grep -o` 的个数）。
- **provider 接线的端到端验证要正负对照**：正向「真 key 有应答」会被「静默回落到默认 provider」骗过；必须再加一次负对照
  （换假 key）拿到**目标 endpoint 的错误信封**才算数 —— 本轮 `HTTP 401 invalid_key`（token-plan-cn 的信封）证明请求真的打到小米，而不是回落 DeepSeek。
- **`npm i -g` 会清掉包目录里一切「不在 tarball 内」的文件** → 升级前的 `cli.js.bak-*` 若放在包目录里（`%APPDATA%\npm\node_modules\@vegamo\deepcode-cli\`），**同一条升级命令就会把它抹掉**（2026-10-07 实测：本轮备份 + 10 个历史 `.bak` 一并消失、目录只剩 tarball 内容）。备份落点必须在包目录之外（本机 = `C:\deepcode\.deepcode\cli\cli.js.bak-*`）。自检 = 升级后 `dir` 该目录，文件集应与 tarball 内容一一对应；重建丢失备份用 `npm pack @vegamo/deepcode-cli@<旧版>` + `.mr` 补丁脚本。
- **Windows 上 `EPERM: operation not permitted, open` 先数 ACE，别先怀疑锁/只读**：
  `(Get-Acl <p>).Access.Count`（或 `icacls <p>`）—— `D:AI`/`D:PAI` 且 **0 个 ACE** = **谁都打不开**
  （属主也不行），Node/libuv 把它报成 `EPERM`。定性顺序：ACE 数 → 进程持锁（`Win32_Process`）→ 只读位
  （Windows 上 POSIX mode 是死的；`Archive` 只是归档位）。同一份文件连 `cp` **读**都被拒 = 权限判定。
- **`icacls <目录> /inheritance:r` 会动子项**（不带 `/t` 也传播）：子项若只有继承 ACE，会被剥成
  **0 个 ACE**。加固「内容由别人写」的目录固定顺序 = `grant (OI)(CI)` → `inheritance:r`；
  只授 `F`（缺 `(OI)(CI)`）会让整棵子树**失去继承兜底**，之后新建的对象只能靠创建进程的 token 默认 DACL。
- **量行尾时别用 `read_text()`** → `pathlib.Path.read_text()` 默认做 universal-newline 翻译，把 CRLF 读成裸 LF
  ⇒ 用它数行尾**恒得 0 个 CRLF**，得到「整文件已是 LF」的**假阴性**。本轮沉淀后的自检就踩了这个：
  写回明明按字节拼的 CRLF，验证脚本却报 `CRLF=0 bare_LF=1929`，险些去「修」一个不存在的问题。
  判据 = 量行尾只能用 **`read_bytes()` + `b.count(b"\r\n")`**；`read_text()` 只适合看内容、不适合看行尾
  （与 2.9.21 ④ 的 `newline=""` 陷阱是同一件事的**写侧/读侧**两面）。
- **「消耗巨大」是总量还是效率，先归一再下判断** → 总量只反映**会话时长 × 速率**，不反映浪费。
  本轮 6.44 亿被当成「今天烧的」，实为一个 **73.2 小时**长会话的累计；按 `req/h` 与 `ctx/req` 归一后
  它只比该用户历史中位数高约 10%。判据三条：**① 会话存活时长 ② `req/h` ③ `ctx/req`** —— 三个都在
  常态带内 ⇒ 问题不在「烧得凶」而在「跑得久」，或者**根本在别的系统上**。
  另：共用同一个 API key 的两套系统（CLI 与 DSH）在账单页是**合并计数**的，归因前先分账 ——
  DSH 侧按 `session.v*.jsonl.zstd` 解压后取 `data.usage.totalTokens` 按天汇总，注意 **v3/v4 同会话
  互为副本、必须去重**（实测不去重会把 1.88B 记成 3.22B）。
- **喂错分隔符不会报错，只会给你一个更绿的答案** → `scripts/desktop_ci_scope.py` 的输入契约是
  **NUL 分隔**（`sys.stdin.buffer.read().split(b"\0")`）；我手动核验时喂**换行**分隔的路径名，
  它**静默**返回 `desktop_changed=false` ⇒ 我据此对用户断言「CI 会整个跳过 desktop 作业」（**错的**）。
  同一份 diff 换 `git diff --name-only -z` 立刻得 `true`。判据：**复现 CI 的脚本必须与 CI 用同一个
  分隔符/协议**，且对「输出不合预期」要**显式告警**（`!! scope 输出不合预期`），不许静默兜底成保守值。
- **既有红要有基线，否则判定没有信息量** → 真机整轮 9 作业里混着 **5 条既有红**（3×`pytest_rc=1`
  各 `89 failed, 2485 passed`；`precommit_rc=1` 红在**旧 commit** 的 ci-tree；`gitleaks_rc=1`
  6 处全在测试夹具）⇒ 全塞进一句 `FAIL` 等于没判。做法：`known-reds.txt` 每行一个 glob
  （`job-test-py3.*:pytest_rc`），命中即降级成 `KNOWN-RED` 且**默认仍退 1**
  （`PREFLIGHT_ALLOW_KNOWN_RED=1` 才退 0）—— 基线是为看清**有没有新红**，不是把红洗绿。
- **`$(...)` / 管道 = 子 shell，状态传不回来** → 作业函数里设的 `PREFLIGHT_STATUS` 出不了子 shell
  （自测里表现为「脚本明明报了 FAIL 却拿到 rc=0」，害我先去怀疑脚本逻辑）⇒ 要退出码只能
  `bash run-ci-jobs.sh preflight > log; echo $?`。同理：跑前把本轮日志 `.stale` 改名，
  否则「本次没跑出来」会被上一次的绿顶替；以及**别在脚本运行中改脚本**（bash 边读边执行）。

- **复现 CI 时先找「门」，判「干净」时取最原始的判据** → ① GitHub Actions 的 job 级 `if:`
  （`needs.*.outputs.desktop_changed == 'true'`、`github.event_name == 'workflow_dispatch'`）不满足时
  **整个 job 跳过、workflow 依旧报 success** ⇒ 照抄判定的本地 replay 会把「跳过」复现成一片绿；
  做法是默认强制放行 + 把跳过路径**显式打出来**（「没跑」必须看得见）。② 判「工作树是否干净」
  **别用 `git diff`** —— 它把**行尾层**差异归零（本例 `tauri build` 把 tracked 的
  `desktop/src-tauri/Cargo.toml` 以 LF 重写，内容**逐字节相同** ⇒ `git diff` 空、`git status` 报 ` M`），
  也别用 `git check-ignore` 判**目录**规则下的路径（假阴性）—— 取 `git status --porcelain` 这个最原始的判据。
- **「工具装了」与「工具接线了」是两件事** → 隔离式/便携工具链（本例 `~/ci-tools/{rustup,cargo}`）只要
  **home 变量没接**（`RUSTUP_HOME` / `CARGO_HOME`），shim 照样会被 PATH 找到、一跑就报
  `could not choose a version of cargo ... no default is configured` —— **查得到 ≠ 跑得了**，
  `command -v` 会骗你。验收判据必须是**真跑一条该工具的命令**（本例 `cargo --version` +
  `cargo fmt --check`）。反向也要记住：裸命令全 MISSING 时先问「是不是被**刻意**隔离在某个盒子里」，
  别急着重装出第二份（模式 22）。
- **钩子/门禁脚本「在磁盘上存在」就当成已落地** → 它可能**从未被 git 跟踪**（只是没人 `git add`），
  于是新克隆上钩子指向不存在的文件；更隐蔽的是**本机也从未真正执行过**（`--staged` 输入集合为空
  时照样 `exit 0`）。判据不是退出码，是**检查器的输入集合**（见模式 27/28）。
- **会 `grep` 自己的门，注释里写它要拦的东西** → 自泄漏：`scripts/check_local_paths.py` 的注释
  原本写着本机真实用户名（`C:\Users\<真名>\...`）作为反例，而门一被纳入 git 就**立即命中自己**。
  同类：`.gitleaksignore` 注释写真实密钥示例。反例要**变形到不匹配自身规则**（本例改成
  「a Windows user-profile path」这样的文字），或写进 allowlist 并给出理由。
- **把「落点」只当成路径字符串写进文档/台账，不做机械校验** → 散文会漂移（本例台账写
  「待接线」而代码早接了、落点写了不存在的 `tools/base.py`、断言沙箱「起不来」而实机正常）。
  落点断言必须**可执行**：`path::symbol` + 存在性 + **跟踪态**；更正历史用**删除线**留档，
  并在扫描前剥掉，这样既能**指名**已废弃的值，又不会让门误报。
- **Windows 上把 ACL/权限修复放在热路径（每次 open/read/transaction 都跑）** →
  每次真起 3 个 `icacls.exe`，一轮测试就是几万个进程；进程创建压力一大，
  `_winapi.CreateProcess` 会**在 `subprocess.run(timeout=15)` 之外**卡几十秒到几分钟
  （timeout 只管子进程创建**之后**的运行）⇒ 测试/会话静默卡死（见模式 17）。
  权限修正应当**只在创建时做一次**，并给「创建」本身也加可放弃的兜底。
- **pytest 里 `@pytest.mark.asyncio` + 没装 pytest-asyncio** → 那两个用例从来**没运行过**，
  只报 "async def functions are not natively supported"（本例 2 个 TUI 用例）；要么装插件，
  要么按仓库现有写法用 `asyncio.run(...)` 驱动。顺带：这类用例首次真跑起来常会暴露
  控制台依赖（`patch_stdout` → `NoConsoleScreenBufferError`），要在测试里 stub 掉。
- **改了 Python 源码不 py_compile 就宣布修好** → 缩进/语法错误到运行才暴露。
- **改完 MCP server 源码不重启** → 旧进程跑旧代码，用户复测仍失败，误判"没修好"。
- **把"输出有二进制"当成 server 卡死** → 实际是解码崩溃，看 server stderr 而不是只盯超时。
- **用 `/tmp` 等 POSIX 路径在 Windows 工具链里** → 路径转换后可能变成 `\\tmp` 无效路径。
- **修复时叠加多个改动一起测** → 失败不知道哪层的问题（一修一验）。
- **.gitleaksignore 注释写真实密钥示例** → 自泄漏。
- **升级覆盖手改过的编译产物 cli.js** → 自定义功能（如 /MODEL 多模型）只存在于
  编译产物、不在上游源码，`npm i -g` 新版本即被覆盖；先 `which deepcode` 确认生效
  cli.js，改前留 .bak，并保留可重打的 patch 脚本（升级后重打）。
- **往 skill 的 frontmatter 里追加含「冒号+空格」的文本** → `version_history_note` 是**未加引号的
  YAML 标量**，写进 `` `restart: unless-stopped` `` / `` `stdin_open: true` `` 这种片段，`yaml.safe_load`
  立刻抛 `ScannerError: mapping values are not allowed here`（它把 `key: value` 当嵌套映射）⇒
  **frontmatter 整块解析失败、skill 可能直接加载不出来**，而**肉眼完全看不出问题**（正文照样是好的）。
  改法：去掉那个冒号（写成「重启策略 `unless-stopped`」「打开 `stdin_open`」）。**追加后必须机械校验**：
  `yaml.safe_load(text.split('---')[1])` + 断言 `version` 与新增条目都在、`### 模式 N` 在正文里。
  另：这类追加**别用会切进已有条目的锚点**（本次就切掉了上一条的第 3 行、留成孤儿行）——锚点要含
  完整到标点的整句，改完 `git diff` 式核对一遍。
- **把 `status=running` 当健康** → 见模式 32：`restart: unless-stopped` 对 **exit 0** 一样重启，
  detached 的 **stdio** 服务会**静默循环重启**（日志全空）；判据只能是 `RestartCount` / `lastExit`。
- **git status 出现成百上千 untracked = 未版本化个人层，不是杂务** →
  `C:\deepcode` 上叠着 ~415 个 untracked 的真实代码/工具/文档（scripts/79、tools/74、
  core 运行模块、docs…），无 git 历史、新克隆跑不起来。不要靠 .gitignore 硬 hide 或
  擅自删；安全网 = 隔离备份仓 `C:\deepcode-personal-bak` + 可复用脚本
  `sync-from-deepcode.py`（逐文件镜像 untracked 源码/文本，跳过嵌套 git/三方工具链/
  二进制/缓存/顶层数字 sysroot，重跑即增量快照）。外层 repo 不动。
- **新增 SessionStart/PreCompact/预热钩子时用同步 `python3 …` + 大 timeout** → 每会话首轮/
  每次压缩白卡 ~120s。一律用 `cmd /c start "" /b python3 …` 分离式(timeout 5–10，见模式 8);
  需拦在工具前的那类(如沙箱校验)才保持同步。
- **shell 长期导出 `DEEPCODE_MODEL`/`MODEL`** → 会静默覆盖 /model 选择，选 scnet/SF 后
  422（env 优先级最高）。显式 settings.model(project/user)应优先于 env；env 只兜底（见模式 9）。
- **移植状态机代码时"顺手优化"语义**（如 claim 时把 status 推到 sent）→ 回收/枯败
  分支的 `WHERE status=?` 与写路径失配，超时租约永远收不回（见模式 11）。
- **只测正向路径就宣布状态机修好** → 回收/超时/丢弃分支可能从未被覆盖过；
  移植后必须为枯败分支补回归测试。
- **拿本地最新 ruff 去复现 CI 的 lint 失败** → 本地 0.16.x 的默认规则集比 CI pin 的
  v0.15.21（E4/E7/E9/F）宽，会对**连 main 上**的文件都报一堆 I001/UP035/BLE001；
  先 `grep ruff-pre-commit .pre-commit-config.yaml` 拿到 rev，装同版本再复现（见模式 12）。
- **「语法修好了」就当格式过关** → exploded 函数调用少了尾逗号，`ruff-format` 仍会红；
  提交前 `ruff check` 与 `ruff format --check` 两条都要跑（见模式 12）。
- **短引号字符串里写裸换行** → 词法层非法，**任何 Python 版本**都炸（不是 target-version
  问题），ruff 报一串 `invalid-syntax: f-string: unterminated string`，并让**所有 test job
  在收集期失败**；要换行就 `\n` 转义或三引号（见模式 12）。
- **Windows 上 `git commit` 被 pre-commit 拦：`ExecutableNotFoundError: /bin/bash`** →
  `.git/hooks/pre-commit.legacy` 的 shebang 是 `#!/bin/bash`，而 pre-commit（由 `.venv` 的
  Windows python 启动）走 `_run_legacy` → `normalize_cmd` 解析不到 POSIX 路径。
  `git commit --no-verify` 可绕过，但会**一并跳过 secret 扫描/文件大小等门禁**，仅在本地点验
  充分时用；根治要把该 legacy hook 的 shebang 改成 Windows 上可解析的形式。
- **换 token 只改 `.env`** → `settings.json`/`.mcp.json`/`.git/config`/脚本硬编码漏改，表现为
  「同一个 token，有的工具好、有的 401」；更阴的是脚本读的**环境变量名**跟 `.env` 里的键名
  不一致（`GITHUB_TOKEN` vs `GITHUB_PERSONAL_ACCESS_TOKEN`）→ 不报错，静默降级成匿名调用
  （见模式 13）。换完必须全仓扫旧值 + 按实测重写「落点清单」。
- **把 `grep -rIl "..." | timeout N` 的 0 命中当权威结论** → grep 输出到管道是块缓冲，被
  `timeout` 杀掉会**丢掉全部已找到的结果并显示 0**（假阴性）。全树扫描要么给足时间、要么
  重定向到文件再判；也别用 `Path.rglob("*")` 扫 `C:\deepcode`（会深挖 node_modules/.venv，
  10 分钟跑不完），要 `os.walk` 遍历时剪枝。
- **在 bash 工具命令里用 `&` 后台跑长任务** → 后台子进程继承工具调用的 stdout/stderr，
  Node 的 `'close'` 永不触发，而超时 kill 是空操作（shell pid 已退出，taskkill 128）
  ⇒ **工具调用与会话永久卡死**（用户视角=「死机、要硬开机」，见模式 16）。
  长任务用 `run_in_background: true`。
- **子进程封装只在单个事件里 resolve（如只认 `'close'`）** → 事件可以永远不来；
  必须有「超时后 / `'exit'` 后强制 settle + destroy 管道」的兜底（见模式 16）。
- **改了源码就宣布修好（不重建/不重打生效产物）** → 本 CLI 生效的是全局 bundle `cli.js`；
  模式 2 的 cwd 守卫 2026-09-01 写在源码里、09-14 实测 bundle 里 **0 命中**并当天复发。
  判据是**生效产物的行为**，不是源码 diff（见模式 2 补注、模式 7/10）。
- **把"非阻塞钩子"当成"安全"** → 异常被吞 + `exit 0` ⇒ 记忆/沉淀类故障**零报错、零日志**，
  只能靠端到端探针发现：拿钩子配置里的**原样命令** + 真实 payload 跑一次，看 stderr 有没有
  "已持久化"这类成功标记（见模式 19）。
- **`rglob("写死的文件名")`** → 上游改名/加版本号（`x.jsonl` → `x.v3.jsonl`）后 **0 命中**，
  静默掉进"取最新"兜底、返回**另一个上下文的东西**——比直接报错更坏（见模式 19）。
- **钩子/定时任务超时，不先分清"同步阻塞"还是"工作太慢"就改分离式** → 后者只是把卡顿挪成
  后台常驻；判据是"拆步计时 + 数量×单价对账"（`656 分块 × 0.49s ≈ 323s` 一算即中，见模式 8 vs 20）。
- **配置里写死绝对路径** → 仓库一重构就是**服务根本起不来**（不是降级）；`plugin tree failed`
  会带上具体路径，用"provider 实际执行哪个文件"全盘 find 反查，别对着报错路径猜（见模式 21）。
- **看到同一组件有多份副本就想"合并成一个"** → 可能把**刻意隔离**的两套（各持一个 DB、互不干扰）
  合成 SQLite 锁竞争；先分清"刻意隔离"vs"漂移残留"再动手（见模式 22）。
- **改完 canonical 副本就宣布"两边都好了"** → canonical 只有**一个**编辑点，但活跃宿主各持
  **物理独立副本**；且**两条链路生效时机不同**：钩子每次事件新起进程（即时生效）、
  MCP 在宿主启动时 spawn 一次（**必须重启宿主**）。判据 = 各副本 `sha256` 是否一致 +
  **进程启动时间 vs 源码 mtime**（进程早于源码 ⇒ 跑的是旧代码，见模式 22）。
  镜像 **DB 的 mtime 停更**还能顺手暴露"这个副本已经死了"。
- **同步镜像时只看 `copied=N`** → `sync-skills-safe.py` 还会**删掉镜像里 canonical 没有的
  `.py`/`.md`（`stale_deleted`）**，宿主专属文件会被静默清掉；同步前先 diff 一次文件清单
  （见模式 22）。
- **重启守护进程只按主进程名杀** → 子进程往往**不叫主进程的名字**（ollama 的模型运行器叫
  `llama-server`），每重启一次漏一批孤儿；内存对不上时**先查 `Memory Compression`**
  （2.5GB 孤儿能拽出 8.6GB 压缩池），只看进程列表会得出"没人占内存"的错误结论（见模式 23）。
- **改守护进程 env 后"重启了还是老行为"** → `SetEnvironmentVariable` 只改 registry，
  **已运行进程树的环境块不会刷新**，`Start-Process` 会把旧值**继承**给子进程；
  必须先 `Remove-Item Env:<VAR>` 再启动（见模式 24）。
- **调参只看"能力够不够"、不看"代价换不换得来"** → `num_ctx` 调大不是免费的，它**直换
  KV cache 显存**：实测 8192 会把三件套从 93.4% 顶到 98.2%（越过 97% WDDM 线，吞吐 43→32 tok/s），
  而最坏输入只要 3528 token、4096 本就够（见模式 24）。
- **新数据源塞进既有共享表** → 复用表 = 复用**检索面**：既有工具会把新数据源当自己的命中返回
  （本例 `cerebellum_memory_search` 把 129 条 skill 当记忆），ref/命名空间还会串类
  （`memory:<skill名>` 展开到 skill 正文）；**回归套件全绿也测不出**，因为它不断言
  "既有返回里不该出现新数据源"。新数据源用**独立表 + 名字去重清理**，别给旧表打
  `WHERE source != 'x'` 补丁（见模式 25）。
- **给既有工具加裁剪/预算参数时默认开启** → 旧调用方行为被改（字段被挪层级、默认不再等价）；
  必须**默认逐字节回退旧行为**（`max_tokens<=0` / `detail="full"` 走原路径），
  且 `used <= budget` 在**每一轮**装配都要成立、装不下就丢弃而非截断（见模式 26）。
- **裁剪层异常时把结果整层丢掉** → 省 token 是优化，丢召回是故障；装配失败必须 **fail-open
  回退全量**（见模式 26）。
- **断言"预算宽裕时只该发摘要档"** → `detail=auto` 预算够时**合法升档到全文**，这是设计行为；
  按它断言 = 假红。断言要写在不变量的方向（`used<=budget`、`0<kept<全量`），
  并把预算**收紧到真的会触发门控**（见模式 26）。
- **多个测试 case 共用一份 DB** → 前面 case 的行污染后面 case 的检索断言，
  症状是"单独跑绿、合起来红"的顺序依赖；每 case 独立库（名字带序号）（见模式 26）。
- **假 embedding 用"字符计数"造** → 长文本被自身长度主导，短 query 与长 content 的余弦被
  稀释到 ~0.01，阈值断言全错，看起来像"检索坏了"；用**字符集合(presence)**造向量（见模式 26）。
- **hermetic 测试没关外部端点**（rerank/embedding 的 URL 没置空）→ 测试真发网络请求，
  时好时坏且不可复现（见模式 26）。
- **Windows 上 `TemporaryDirectory` 退出时 SQLite 连接还开着** →
  `PermissionError [WinError 32]`，看着像 DB 损坏其实是清理冲突；调试期用固定临时目录、不删（见模式 26）。
- **门禁报红先看"红了什么"，不看"检查器怎么选文件"** → 会去修一个跟自己无关的文件
  （本例 file-size 门报的是既有 2301 行文件，而本次改动在 `.gitignore` 排除的 `.deepcode/` 下，
  检查器用 `git ls-files` 根本看不到）；判据 = 被报文件**是否被跟踪** + **本次改动是否在
  检查器的输入集合内**（见模式 27）。
- **既有债务想靠往 `.size-allowlist` 加行"消红"** → 本仓明文禁止往 allowlist 加新文件；
  要么拆文件、要么立项，并向用户**说清"这道门红与本次改动无关"**（见模式 27）。
- **在 `.gitignore` 排除的目录里改动后只看门禁全绿** → 那些门既拦不住也不覆盖
  （`.deepcode/`、`*.ini`、派生的 `cli.js` 都是盲区），必须靠**实机端到端**自证
  （真握手 / 真模型 / 真 DB 调工具）（见模式 27）。
- **`cmd | tail` / `cmd | head` 之后读 `$?`** → 那是**管道最后一环**的退出码，不是 `cmd` 的：
  `pytest ... | tail -20; echo $?` 永远绿（本轮 CI 复现脚本第一版就这么写的，差点把红读成绿）。
  用 `${PIPESTATUS[0]}`、`set -o pipefail`，或干脆别接管道、直接写日志文件。
- **未加引号的变量展开撞上"同名残留文件"** → bash 会把展开后的每个词都当候选命令，命中一个
  **不是脚本的同名文件**（本例变量里是 `Raymond Ginger`，被空格切成 `Raymond` + `Ginger\...`，
  而 `C:\Users\Raymond` 这个 0 字节残留文件正好落在查找路径上）⇒ 走 ENOEXEC 兜底：
  **把那个文件当 shell 脚本执行** ⇒ 报 ``syntax error near unexpected token `('``（**rc=2**）。
  它长得像"测试失败"，其实是**我自己的脚本写错了**——判据：报错指向的是不是**你自己的命令**。
- **作业/复现脚本依赖调用方的 cwd** → 上一个作业 `cd` 进子目录后没回来，下一个作业就在错目录里跑；
  症状是"四条 TypeError 之类的测试失败"，真身却是 `FileNotFoundError: ci-tree/desktop/pyproject.toml`。
  铁律：每个作业/函数**自己 `cd` 到绝对路径**，且**开头断言关键文件存在**（缺文件=环境错，不是测试红）。
- **替换时把锚点吞了** → 用 `old_string` 定位、却忘了把锚点文本写回 `new_string`，结果是
  **删掉结构**而不是插入内容（本轮 `reference.md` 的 `---` + `## 基础设施诊断树` 标题就这么被吞了）。
  判据：**每次替换后读 `diff_preview`**——只看 "Replaced 1 occurrence(s)" 会漏掉这种结构性丢失。
- **仪器要先做正负对照，否则"报绿"可能只是仪器瞎了** → 本轮 `grep -c $'\r'` 与 `grep -cP '\r$'`
  在 MSYS/git-bash 下对**已知 CRLF** 与**已知 LF** 两个文件返回**同一个数**（一个**恒等于行数**——
  模式里的 CR 被剥成空模式 ⇒ 匹配每一行；一个**恒等于 0**）⇒ **零判别力**，而它吐出的 "CR=0"
  恰好就是你想要的答案（**比误报更坏**）。**判据：任何检测先在正例+负例上各跑一次，结果必须不同。**
  同族（都是"观察者自己坏了却报绿"）：`cmd | tail; echo $?`、`text=True` 按 locale 解码、`bash -n` 检不出 CRLF。
- **机器特定信息别随提交出境，也别用白名单绕过** → 本轮提交 `docs/verification.md` 被本仓
  `check-local-paths` 钩子**拦下**（报 `:355 [workspace-root] C:\deepcode`）：环境段里带了仓库绝对路径。
  **门禁是对的**（它防的是这台机器的用户名/盘符跟着提交旅行）。修法 = 换占位符（`<repo-root>`）或相对路径；
  **不要往 `.local-paths-allowlist` 加条目**（那是把门拆了）。同族门禁：`scan-secrets`（密钥）、
  `check-file-sizes`（1200 行）。铁律：**被自己的门拦下，先改内容，别改门。**
- **跨 revision 比失败集没有信息量** → 我拿两次运行的失败集（`89` 与 `108`）做过比较，
  但两次跑的**根本不是同一个 commit**（中间上游动了、worktree 也换过）⇒ 那个差异**连"是不是我改坏的"都答不了**。
  **有效 A/B 的前提是同一个 revision**：先开一棵同 revision 的对照树
  （`git worktree add --force --detach <未打补丁的 sha>`），再比；每个数都要能回答"它来自哪个 revision"。
  同族：`n=1` 的跨环境对比不是对照（模式 33）。
- **`git worktree add` 不污染被检仓库的工作区** → 它只往 `<repo>/.git/worktrees/` 写元数据，
  被检仓库的 `git status --porcelain` 计数**不变**（本轮实测 313→313）⇒ 在"零污染"约束下也能安全地
  并行开出多棵对照树/基线树。**反面**：worktree 目录若落在**另一个 git 仓库内部**
  （如 `~/ci-tools/upstream-wt` 落在 `~/ci-tools` 里），那个仓库的 status 会被灌满 ⇒ 必须进它的 `.gitignore`。
- **「更保守的兜底」也是一种静默失效** → fail-open 到 `true` / 直接跳过 / 无脑重试，方向上"更安全"，
  所以**没人会去查**；但它会让正确性**永久降级**，而现场只留一行 INFO（甚至什么都不留）。
  判据：任何兜底分支都必须能回答"它上次被触发是什么时候、为什么"，否则它就是一个不会被发现的常开开关。
  正解不是删掉兜底，而是**兜底 + 可读原因 + 让体检/周检能发现它**（模式 34）。
- **体检要恒退 0，门才退非 0** → `doctor` 这类"环境是否还忠实"的作业如果退非 0，
  迟早会被接进判定链（CI 里一红就有人去"修绿"），于是体检结果开始冒充门的结果 ⇒ 新的假绿。
  分法：**门 = 判定的输入**（退非 0 有意义）；**体检 = 给人看的报告**（恒退 0，红字写在正文里）。
- **「落后 N 个提交」不等于「要不要 rebase」** → 判断一个 PR 还剩多少价值，必须按**内容**取证，
  不能看标题/作者/日期/ahead-behind 计数（同一个修复完全可能经**另一条路径**已经落地，
  甚至作者就是你自己）。三问：① 同路径**逐字节 sha256**（本轮 4/6 文件 = 上游逐字节相同，
  且其中 2 个是 PR "新增"的测试文件 ⇒ rebase 后是 no-op，还会 add/add 冲突）；
  ② `base..tip` 的**提交数**（只剩 1 个 ⇒ 另一个提交已在基线内 = 已收录）；
  ③ 把 PR 的**实质新增行**（去注释/空行）逐条在 `upstream tip` 里 `grep -Fq`，报「缺失数」
  （本轮 `database.py` 27 条 → **0 缺失**；`private_storage.py` 只剩注释措辞差异，无可执行差异）。
  结论往往是：**别 rebase 原 PR**，而是从上游新起一个只带**真增量**的单提交分支。
- **「缺测试插件 ⇒ 静默假绿」要先查声明文件，且它是版本相关的**（2.9.14 更正 2.9.13 的同一结论）→
  原判据说 `tests/test_tui.py` 的 2 个 `@pytest.mark.asyncio` 用例「函数体一行都没执行、套件照样绿」，
  理由是 `pytest-asyncio` 不在声明文件里。**两个分句都被实测否证**：包元数据在 `setup.py`
  （`pyproject.toml` 只有 `[build-system]` + 工具配置），`extras_require["test"]` 自 2026-08-02
  （`757b34a5`）起就声明 `pytest-asyncio>=1,<2`，`scripts/ci/requirements.lock` 钉 `1.4.0`，
  CI 装的正是它（PR base `4bb4fd9c` 上也在）；且 lock 钉的 **pytest 9.1.1** 上缺插件是
  **2 failed / rc=1**（`-p no:asyncio` 实测），报文才仍是 `async def functions are not natively
  supported.` ⇒ 钉版上「照样绿」**不成立**（老 pytest 的行为本轮 **NOT RUN**，别外推）。
  可机械判据：① `grep -n pytest-asyncio setup.py setup.cfg pyproject.toml scripts/ci/requirements.lock`
  —— **四个都要查**（同模式 18：只查 `requirements.txt` 就是这个陷阱）；② 看用例的 PASSED/FAILED
  **计数**，别只读那句报文。
  同族：观察者自己瞎了却报绿（2.9.5）、门"在磁盘上"却"不在仓库里"（模式 28）。
  **元教训**：同一误解在本文件（2.9.13）与 `reference.md` 第 32 行之间来回复活了一次 ⇒
  更正必须落在**声明该结论的地方**，只改 reference.md 不够。
- **Node 25 起 `--experimental-webstorage` 默认开** → Node 自带的 `localStorage` **抢在 jsdom 之前**
  装到 globalThis，jsdom 的实现被 shadow（本机实测 `TypeError: localStorage.clear is not a function`，
  整套前端测试大面积红），而 CI 的 Node 22 全绿 ⇒ **「本机红 / CI 绿」先按运行版本分环境**（模式 18）；
  `desktop/` 在本机跑测试要 `NODE_OPTIONS="--no-experimental-webstorage"`，且版本必须写进证据。
- **大小写不敏感 FS + 仅大小写不同的文件名** → tsc 报 TS1261/TS1149/TS2305，形态是**模块解析失败**
  （\"has no exported member\"），**不是**\"文件重复\" ⇒ 极易误判成代码错；Linux CI 撞不到 ⇒
  文件名要**唯一到大小写**（本轮把 `conversationSplitter.ts` 并进 `conversationWidthResize.ts` 顺带治了它）。
- **MCP server 的「单次畸形输入」打死整个 server** → lone surrogate（`'\\udc92'`）在
  `agent_sdk_server.py` 的 `append_event` 写 SQLite 时抛 `UnicodeEncodeError: surrogates not allowed`，
  异常**抛穿主循环** ⇒ 工具面 100% 消失（不是拒绝那一次调用）；判据 = server stderr 里的
  `UnicodeEncodeError`；修复方向是**入库前归一**（模式 1 的**写入方向**变体）。
- **测试全绿 ≠ 契约没破** → 本轮 283 个前端测试全绿，独立两轴评审仍报出「组件里存在**第二条
  appearance 写入路径**（拖拽预览每 pointermove 全量重刷主题）」与「拖拽的尺与显示的尺**不是同一把**」
  —— 这两类问题作者自测**结构性看不见**（断言只覆盖值与 DOM，不覆盖\"谁写的\"与\"尺子是否同一把\"）
  ⇒ 评审是**必做步骤**；但评审是**假设**：本轮 4 条里 2 条经回到代码核验后**不成立/越界**，
  采纳前必须核对判据（模式 27）。
- **哨兵值陷阱：持久化配置项的「最大值」有特殊语义时，像素→值不能直接换算** →
  本轮 `conversationWidth` 的 `100` 不是\"更宽\"而是\"跟随容器\"（`min(820px, 100%)`），
  在 >820px 的窗口上 100 渲染**比 99 更窄** ⇒ 正解 = 在**实测渲染尺寸**上做**增量映射**
  （起点用 `projectPercent` 反算）+ 把哨兵**排除出可拖域**（[40,99]），哨兵只留给滑块/双击；
  居中布局还要先问清「句柄与列的百分比各自相对谁」——本轮句柄锚 `.workspace`、列居中于
  `.conversationScroller` 的内容盒，经典滚动条 8px 让真边缘偏最多 4px（增量映射下是常量偏移、不累积）。
- **`git push` 卡满 300s 超时 ≠ 凭据坏了** → 实测 `fatal: unable to access …: Connection timed out
  after 300050 milliseconds`（形态极像 token 失效）；先用**短超时 curl 分别探域名**：`github.com`=000 /
  `api.github.com`=200 / `codeload.github.com`=301 = **域名级分流**，再扫本地代理端口（`curl -x
  http://127.0.0.1:7890` 得 200）⇒ 用**一次性参数**推：`git -c http.proxy=http://127.0.0.1:7890
  -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 push -u origin <branch>`，**别写进全局 git 配置**
  （本机其他仓库/工具不该被动换出口）。能从凭据库顺利取出 token（`git credential fill` 只打印
  `len/prefix`，值不落日志）本身就是「认证没问题」的反证。
- **fork PR 的 CI 状态判据是 `commits/<sha>/check-runs`，不是 `actions/runs?head_sha=<sha>`** →
  后者对 fork PR 实测恒返回 **total_count 0**（判据选错 ⇒ 把**在跑**的 11 个 run 判成「CI 根本没跑」，
  是假绿家族的**镜像**形态）；要等结果就轮询 `check-runs` 直到无 `in_progress`。没有 `gh` 也能开 PR：
  token 从 `git credential fill` 取、先 `GET /repos/<owner>/<repo>` 读 `default_branch`（别硬编码 main）、
  开前 `GET .../pulls?head=<fork-owner>:<branch>&state=all` 查重，再 `POST .../pulls`
  （`head=<fork-owner>:<branch>`）。另：contents API 列出的 workflow 文件名带 `\r`（CRLF 仓库）⇒
  拿它拼 URL 会**静默 404 / 空响应**，用显式路径或 `tr -d '\r'`。
- **frontmatter 的单行裸标量会被「空格 + `#`」静默截断** → 本轮 `version_history_note`（单行 plain scalar）
  的文本里带「上游 #151」，那个 ` #` 在 YAML 里**起注释** ⇒ `safe_load` **照常成功**、文件肉眼完好，
  但 `d['version_history_note']` 的值**从「上游」处就断了**，2.9.16 整段 + 2.9.17 全部**从未进入值**。
  修法 = 长文本一律写 **`|-` 字面块标量**（块内 `#` 是字面量）；判据必须升级为**内容断言**
  （`v.rstrip().endswith(<刚写的那段>)` + 关键 token 存在性，实测 value len 8164 / endswith True），
  「`safe_load` 没抛」**不足以**说明值完整 —— 与 2.9.13 的裸标量坑**同族**：解析成功 ≠ 内容正确。
- **`document.fonts.check()` 答的是「能不能渲染」，不是「装没装」** → 缺失族照样经 fallback 渲染成功，
  所以它**恒为真**：真引擎实测（Edge/WebView2 153.0.4234）扫 Windows 注册表来的 39 个族**全 true**，
  含哨兵 `__Absent Font 12345__`（与注册表一致率 **0/39**）⇒ 用它当「已装字体」判据的选择器在任何机器上
  给同一份列表（上游 #161/#162 的「only fonts actually present」声称据此**不成立**）。可用替代：
  `new FontFace(n, \`local("…")\`).load()`（装了就 resolve、没装 reject `NetworkError`；实测 17 候选恰好
  报出本机真实存在的 6 个）。对照：canvas 宽度法 36/39 且假阳性 `Roboto`/`Helvetica`；`queryLocalFonts()`
  抛 `SecurityError`（需用户手势 + 权限）⇒ **挂载即填充**的场景用不了。
- **测试替身把「假设」写死 = 缺陷的隐身衣** → 旧测试的假 `document.fonts.check` 编码了「它会报告缺失」
  这个**假设**（而非实测行为），于是「下拉列出全机所有族、装没装都列」这一缺陷**长期全绿**；
  本轮最强教训。判据：替身必须复刻**实测**行为（正/负两种结局都测），并且要有一条断言把
  **不许回退的旧路径**钉死（本例：`expect(checkSpy).not.toHaveBeenCalled()`）。
- **Windows 字体注册表是「字体文件」注册表，不是族名 oracle** → 它的键是厂商标签：`Cascadia Code Regular`
  是 `CascadiaCode.ttf` 的 **full name**（族名 id1 = `Cascadia Code`），`SegUIVar.ttf` 的 id1 是
  `Segoe UI Variable` 却**不可解析**（系统只把光学尺寸 `… Text`/`… Display` 暴露为族）。
  后果：拿「候选名 ∈ 注册表」做对账得 15/17，那 2 行**是 oracle 的命名问题、不是探测器错** ——
  若就此收工会把正确实现判死。做法：先用 TTF `name` 表（id1/4/16）或真引擎逐名判定对齐
  「**标签 / 全名 / 族名**」三套命名，再谈一致性。
- **走代理 `git push` 中途断流 ≠ 体积大** → `send-pack: unexpected disconnect while reading sideband packet`
  看着像「推的太多」，实测待传仅 **1196 对象 / 1.47 MB**。先量体积排除该假设
  （`git rev-list --count --objects HEAD ^<remote-sha>` + `git pack-objects --stdout --revs | wc -c`），
  再换协议层参数：`-c http.version=HTTP/1.1 -c http.postBuffer=524288000`（本轮一次成功）。
  `http.lowSpeedLimit/lowSpeedTime` 只治「低速」，治不了「协议层断流」。
- **README 里的「提 PR 前完整验证序列」跑不全时，要逐项 NOT RUN** → 本仓库 `desktop/README.md` 明示
  序列含 `setup:sidecar` / `build:sidecar` / `audit:licenses` / `cargo fmt` / `cargo clippy` / `cargo test`
  —— 只说「四门全绿」（tsc/lint/vitest/build）是**不完整的真话**，等于让读者以为按标准验过。
  同理，被环境挡住的门要按**脚本原话**记录（本轮 `audit:licenses` 实测 `RuntimeError: the sidecar
  environment is missing; run npm run setup:sidecar first`）——**被阻塞 ≠ 失败 ≠ 通过**。
- **用户可见文案与代码注释都是一种断言，要能指出「产出它的那一行」** → 本轮我给 `fontFamilyMono`
  写描述时写了「terminal output 会跟随该设置」，而 xterm 的字体是 `TerminalPanel.tsx` 里的**构造字面量**
  （paints its own canvas ⇒ CSS 变量到不了它），**两条独立评审轴各自命中**这处硬伤。判据：文案里每句
  「会/支持/覆盖」都要能指名代码行；指不出就改文案、或**显式声明边界**（明说「终端用自己那套」），
  **不许留沉默缺口** —— 沉默缺口会让用户按文案建立错误预期，且没有任何测试会红。
- **独立评审的报告（含两轴）里，每一条都是假设** → 复审报「新注释与 `tokens.css` 矛盾（界面列表也进了
  mono 栈）」，`grep -rn --font-ui-preferred src` 实测它只出现在 `:root font-family` **一条**声明里、
  两个变量从不共存于同一声明 ⇒ **证伪**（2.9.16 同款：4 条里 2 条不成立）。结论采纳前必须先把判据
  落成可执行命令；**评审的价值在「迫使你去核验」，不在结论本身**。
- **拿 reasoning 模型做评审时 `max_tokens` 是「推理预算」不是「报告预算」** → `router_query` / 直连
  `deepseek-v4-pro` 给 1600 输出 token，`completion_tokens_details.reasoning_tokens=1600` 全被思考吃掉
  ⇒ 回来的只有推理链截断、**报告为空**（看着像「模型不会写报告」，其实是预算给错）；把预算加到 8000
  又撞 **MCP 60s 超时**（`Timed out after 60000ms waiting for MCP server "router-mcp"`）。可用配置 =
  `router_provider_chat`（直连、不再叠路由的思考开销）+ `deepseek-v4-flash` + `max_tokens 2500`：
  实测 ~9s 出完整报告。**两轴要分两次调用**才算「独立上下文」，同一上下文里问两遍不算两轴。
- **别在别的文件重新发明已有的契约测试落点** → 本仓库 `desktop/src/styles/tokens.test.ts` 已经在测
  `tokens.css` 的契约，新增断言应加进它，而不是在 feature 目录再写一份读 CSS 的测试。两个写法敏感点：
  ① **vitest 下 `import.meta.url` 是 `http://` 而非 `file://`** ⇒ `readFileSync(new URL("...", import.meta.url))`
  抛 `The URL must be of scheme file`；本仓库的做法是 `resolve("src/styles/tokens.css")`（相对 Vite root）。
  ② 契约解析器的声明正则要求 `:` 与 `;` 之间**至少 1 个字符** ⇒ 空自定义属性必须写成 `--font-mono-preferred: ;`
  （**空格不可省**），写成 `--font-mono-preferred:;` 在测试眼里等于「没声明」。
- **空的自定义属性要「声明」而不是「省略」** → `var()` 不带 fallback 且变量**未定义**时，整条
  `font-family` 声明会在 computed-value 时**失效**（不是回退到内置栈）。所以「默认不生效」的正确写法是
  `--font-mono-preferred: ;` 让它作为空串参与拼接，这样默认渲染与改动前**逐字节相同**（也是让「加预算/
  加默认值」不构成回归的判据，见模式 26）。
- **同一环境故障别重复发现** → Node 25 起自带的残缺 `localStorage`（`clear` 不是函数）让 `desktop/` 前端
  套件整片红、CI（Node 22）全绿，**2.9.16 已记**并给了 `NODE_OPTIONS=--no-experimental-webstorage`；
  本轮却又花一轮 `git stash` A/B 重新推了一遍。教训：`desktop/` 测试报错**先查本 skill 的常见坑**，
  A/B 只该用来确认「不是本次引入」，不该用来重新发明已知答案（A/B 手法本身是对的：在未改动的 HEAD 上
  复现同错 ⇒ 与本次改动无关，见模式 18）。
- **JS 写入值 ↔ CSS 拼接语法之间的接缝，两套单测都测不到** → 本轮新增的 `--font-mono-preferred`
  是被**前缀拼接**进 `--font-mono` 的，而 CSS 那个位置**没有逗号**（`var(--font-mono-preferred) "SFMono-Regular", …`）
  ⇒ 拼起来合不合法完全取决于**写侧**有没有补尾逗号：`JetBrains Mono,` 是两个族名，`JetBrains Mono`
  会被解析成**一个**假族名 `"JetBrains Mono SFMono-Regular"`。① 判据错位：单测断言「值」
  （`toBe("Cascadia Code,")`）、契约测试断言「CSS 里存在 `var(...)`」，**都绿也不覆盖「拼起来合法」**；
  ② 只有**真引擎**能测：`desktop/node_modules` 自带 playwright，`chromium.launch({channel:"msedge"})`
  起本机 Edge（= Tauri 在 Windows 用的 WebView2 同源引擎），把**构建产物** CSS 内联进探针页，
  `getComputedStyle(el).fontFamily` 读实际解析值，**三态对照**（无偏好 / 有偏好 / **反例：去掉尾逗号**）；
  ③ 反例必须真跑：实测去掉尾逗号后整条 `font-family` **被丢弃**、等宽文本回落到**界面字体**
  —— 没有反例就分不清「机制本来如此」还是「恰好能跑」。附：MCP 的 playwright 服务器配置是
  `channel=chrome`，本机没装 Chrome ⇒ 直接报 `Chromium distribution 'chrome' is not found at …`，
  别据此判「浏览器不可用」（模式 22「装了 ≠ 接线了」的反向：**工具在别的目录里躺着**）。

- **用另一个工具的绿灯去否证这个工具的红灯** → 必须先确认两者**看的是不是同一个输入**、以及**谁的判定有后果**。
  本轮实例：同一份 `SKILL.md`，严格 YAML 失败（⇒ 宿主 `catch` 兜底把 `description` 置空），而小脑的容错解析器读得一字不缺
  ⇒ 我据此**撤销了一个本来正确的结论**。「这个文件坏没坏」在**多解析器**场景下是**伪命题**，判据只能落在**有后果的那条路径**上。
  同类：判断「某文件是否损坏」之前先问「**有几个解析器在读它**」。
  权威视图优先选**被测系统自己渲染出来的东西**（本例 = 宿主给模型的 skill 目录），而不是任何间接探针（索引 / 缓存 / 日志）。

- **配置字段 ≠ 生效开关** → 字段能被 schema 解析，不代表有代码**在场**读它。本轮实例：
  `DEEPCODE_AGENTS__DEFAULTS__CONTEXT_WINDOW_TOKENS` 能进配置对象、也能被 pydantic 解析，
  但 `runner._maybe_compact` 用的 `budget` 来自 `core/events/session.py:442-446` 读的
  **`DEEPCODE_CONTEXT_WINDOW`** ⇒ 拿前者推「会不会触发压缩」是**空推**。判据 = `rg` 出**读它的那一行代码**，
  不是「它在 schema / 文档里存在」。调试开关尤其如此：**先找到读它的那行，再决定设哪个变量**。

- **分离式钩子（独立进程）必须自证「我跑过、我写哪个库」** → 引擎用 `create_subprocess_exec` 起钩子、
  异常被吞、退出码 0 就完事 ⇒ 「日志里没有」既可能是**没触发**，也可能是**触发了但写失败 / 写去了别的库**。
  本轮给 `cerebellum_dispatch.py` 加：**首行带 `db=<目标库>` 的头** + 子进程 stderr 追加进同一日志 +
  非零退出留痕（fail-open）+ >1MB 轮转。有了它，后面三件事（PreCompact 是否真发、GBK 崩在哪、
  条目进了哪个库）才变可查。多副本 / 多库环境里，**日志不带库名 = 无法归因**。

- **计数断言只用「当场测量」，不要拿历史数字对账** → 记忆 / 索引类计数**本来就漂移**：本轮
  `semantic_entries` 早上 **1863**、傍晚 **1831**，期间只跑过 dreaming（聚类归档会合并条目）
  ⇒ 若拿早上的数当基准，会把**正常巩固**读成「丢记忆」。要证明「写了 N 条」，就**围绕这一次动作**
  取 before/after，并同时报 **库名 + 表名 + 前后计数**（本机：`cerebellum.db` / `session_summaries`，
  会话 `3d6dbea8…` 由 0 → 1 行）。

- **探针用错解释器 ⇒ 会得出「门禁根本不存在」的错误结论**（模式 28 ④ 的加强版）→ 「本机有没有
  pre-commit」**不能**拿手边的 `python3` 去 `import`：PATH 上的 `python3` 是
  `…\AppData\Local\Microsoft\WindowsApps\python3`（3.14，**没有** `pre_commit`），而
  `.git/hooks/pre-commit` 的 shim 里钉着 `INSTALL_PYTHON='C:\deepcode\.venv\Scripts\python.exe'`
  （`.venv/Scripts/pre-commit.exe` 也在）⇒ 门**真的跑了**（10 道全绿），我却先写下「提交时这些门不会跑」。
  **判据 = 读钩子 shim 的 `INSTALL_PYTHON`，或直接看 `git commit` 打印了什么**。通则：凡得出
  「某能力不存在」的结论，先问一句「**我用的是不是它实际用的那个运行时 / 那份配置**」。
- **用外部 `Stop-Process` 强杀去测计划任务「崩溃自启」⇒ 得到「零重启」的假象**（2026-10-22，
  模式 49）→ 外部强杀杀的只是任务的 **Exec 子进程**（`pythonw.exe`），Task Scheduler 认为该任务
  实例**仍在运行**、从未进失败终态，`RestartOnFailure` **根本不触发**（配置明明是对的）。判据 =
  导出任务 XML 看 `<RestartOnFailure>`（用 `Start-Process schtasks.exe /query /tn ... /xml ONE`，
  进程数会骗人），别拿进程数/强杀后不重启去断定「自启坏了」。通则：测「崩溃自愈」必须让任务
  **自己**从内部异常退出进失败终态；`RestartOnFailure` 不重试「启动即退」（配置错误 `return 2`），
  只重试「跑起来后崩」（`bridge.run()` 抛异常 `return 1`）—— 两类要分开验证。
- **飞书 bot「进程活着但每条命令都 command failed（NOT_CONNECTED）」**（2026-10-31，模式 50）：
  app_server 控制 RPC 断连后旧 `_rpc_request` 无自愈、异常被 `handle_message` 兜底吞掉 ⇒ 飞书 ws
  活着事件照收，但每条命令 100% 失败（僵尸，不是崩溃）。修在 `_rpc_request` 边界：仅
  `stable_code=NOT_CONNECTED`（provably 未发出）重连 + **单次**重试；RESULT_UNKNOWN 绝不重试
  （可能已发出，审批类副作用会重复执行）。重连去重用 **identity 比较**（`self._rpc is not dead`）
  折叠并发 waiter；补账（reconcile + sweep，均幂等）放**锁外**——sweep 自身发 RPC 可重入而
  `asyncio.Lock` 不可重入。部署三件套：fix mtime > 进程启动时间 ⇒ 必须重启；venv shim + 真解释器
  = 2 PID 一对，任务进程对 + 孤儿手动进程对全杀再 Start；`Start-ScheduledTask` 不带 `-TaskPath`
  报 0x80070002（文案指任务定义路径，误导），`LastTaskResult=267009` 是 SCHED_S_TASK_RUNNING
  正常码不是错误。
- **飞书审批卡片按钮点了报「出错了，请稍后重试」（200340）但 bridge 日志零记录**（2026-10-31，
  模式 51）：lark-oapi v1.7.5 `_handle_data_frame` 对 `MessageType.CARD` 帧直接 return——不派发
  handler、不写 response 帧（上游 issue #126）；飞书客户端等 response 超时 3s 即报 200340。
  判据 = ws 收到帧但 handler 从未被调用 + bridge 日志零记录。修 = monkey-patch 实例级
  `_handle_data_frame`，CARD 帧走 `_do_without_validation` 派发 + 构造 Response 写回；
  非 CARD 帧 delegate 到 original。三条纪律：① SDK 静默丢帧零日志比抛异常更难查；
  ② monkey-patch 实例级属性是修 SDK bug 的安全模式；③ response 帧必须写回（只派发不写回
  = 客户端仍超时）。
- **看到 `git diff` 里旧 hunk/符号消失就断定「rebase 把功能弄丢了、要恢复」**（2026-11-03，
  模式 54）→ diff 只证明**符号**没了，不证明**行为**没了。恢复前必做行为等价三步：
  ① 旧 hunk 翻译成不变量清单；② 新基线找保证同一不变量的行（本例 `compactPrefixes` 的
  `lastSummary` 约束原生提供传递式累积、`selectedIds → compacted:true` 提供退休）；
  ③ 跑钉住该不变量的测试。跳过核验直接「恢复」= 把旧补丁插回已被上游删除的路径，制造双实现
  （上游已原生实现同一行为时，恢复是负收益）。
- **断言能被被测路径之外的来源恒真匹配 ⇒ 断言空转、测试绿零信息**（2026-11-03，模式 54）：
  `/compacted-summary/` 可被压缩 prompt 模板自身（`prompt.ts` 插值 `SUMMARY_OPEN_TAG`）匹配
  ⇒ 压缩根本没发生也照样绿。判据 = 先证明「**只有被测行为能产出该字符串**」（拿它 grep 模板、
  常量、日志头等非被测来源），恒真断言不算证据（同族：marker 计数 ≠ 接线验证，2.9.27③；
  两套单测都看不见的接缝，2.9.20⑤）。
- **看到 `deepcode -x` 一次性 resume 正常就断定「会话没坏」**（2026-11-04，模式 55）→
  `-x` 每个进程都没有 `requestUsageAnchors`，测量走估算（比 provider 真实 prompt 低约 50%），
  压缩触发条件根本没到，于是**症状在单轮里系统性不可见**；TUI 同一进程第二轮 anchor 建立后才复发。
  判据 = 同进程连发两轮，或临时把 `autoCompactWindow` 压到当前估算以下强制走压缩路径；
  「一次性跑通」不是「会话健康」的证据（同族：阈值没到 = 压缩路径一行没执行，2.9.23）。
- **升级后照抄旧补丁清单 / 按固定文件名打补丁**（2026-11-04，模式 55）→ `@vegamo/deepcode-cli` 0.5.0
  把代码从 `cli.js` 搬进 `chunks/chunk-<hash>.js`，哈希文件名每次升级都变；旧 v040 / compact-20260919 /
  skillcatalog 补丁**全部失效**且已被上游原生实现取代（多 provider、摘要回收）。
  正确姿势 = **按锚点扫描所有 chunk**（脚本内遍历 `chunk-*.js`、命中数 ≠ 1 即 abort），
  并先在 vanilla 里数「被补的符号还在不在」，而不是无脑重跑历史清单（2.9.26② / 2.9.27① 同族）。
- **换模型/指定非 active 供应商模型报 400 Unsupported model 或 404 model not found**（2026-11-10，模式 56）→ 先做「同配置只换 active」的正负对照：400↔OK 翻转即钉死 provider 归属错配（model 与 baseURL/activeProviderName 独立解析、请求时无归属查表），修 settings.ts 唯一归属调和（唯一才切、歧义不硬失败、无 models 目录不切换）；esbuild 剥注释，落地核验 grep modelOwners。
- **报「Compaction did not reduce」就默认是模式 55 的 retain 越冲、直接打 bundle 补丁**（2026-11-11）→ 先算**不可压缩底座**（`isFixedContext` + 工具 schema tokens）vs `threshold=min(autoCompactWindow, input−output)`：底座 ≥ 阈值 = **配置问题**（抬 `contextWindow`/`autoCompactWindow`），底座 < 阈值才是 retain 越冲（模式 55）。非 V4 模型（如 mimo）`getDefaultContextWindow` 默认 262144 常低估真实窗口。
---
另含 **某个 MCP server 静默不加载/工具整片消失**（模式 59：`mcpServers.<name>` 在不同配置层被**按字段深合并**，拼出「A 的命令 + B 的参数」的非法条目 ⇒ 进程启动即退、握手从未发生、宿主零报错地少掉一整片工具）：当用户说 "playwright MCP 不正常"/"MCP 工具不见了"/"某个 MCP 没加载"/"工具列表里没有 xxx"/"MCP 明明配了却没有工具" 时使用。


## 相关技能

| 技能 | 职责 |
|------|------|
| `deepcode-tool-discipline` | 工具调用三大铁律 + 失败诊断四原则 |
| `dsh-harness-repair` | DSH（DeepSeek Harness）专项修复 Playbook |
| `deepcode-repair-strategy` | Docker/WSL 类环境修复策略 |
| `deepcode-agent` | Agent 线程派生系统源码知识 |
| `deepcode-agent-sdk` | Agent SDK（HTTP/MCP/Python 嵌入）源码知识 |
| `deepcode-cerebellum` | 小脑记忆引擎（沉淀机制依赖其记忆库） |

历史案例明细 → 见 [reference.md](reference.md)。

## 触发范围（完整触发词与场景）

> 以下为原 `description` 全文（2026-11-03 因超出 Agent Skills 1024 字符上限移入正文，内容未删改，仍作为触发判据的补充材料）。

DeepCode 基础设施修复总纲 —— bash/SDK/MCP server/CLI 核心模块/引擎等
DEEPCODE 自身基础设施的修复方法论 + 强制沉淀更新机制。
Use when 修复 DeepCode 自身（bash 工具、SDK、MCP server、CLI、引擎）
报错/崩溃/卡死/死锁，
or when user says "修一下"/"又挂了"/"报错"/"卡死"/"崩溃"/"死锁"/"假死"/"修复",
or when a repair needs logging into this skill.
另含小脑/记忆链路（模式 19~27）：组件自动记忆**静默全丢**（钩子退出码 0 却什么都没写、
非阻塞钩子把异常吞掉 ⇒ 故障 100% 不可见）、生命周期钩子超时（**先分清"同步阻塞"还是
"工作太慢"**，后者必须做增量）、配置写死绝对路径在仓库重构后失效导致**整棵 plugin tree
崩、服务根本起不来**、同一组件多副本分裂（**先分清"刻意隔离"与"漂移残留"**再收敛）、
守护进程重启留下**子进程孤儿**（名字不含主进程名 ⇒ 杀不到；内存对不上先查 Windows
Memory Compression）、ollama 驻留/上下文两笔账（全局 `OLLAMA_KEEP_ALIVE` 静默架空调用方
声明；`num_ctx` 直换 KV cache 显存，**别顺手调大**）、新增数据源塞进共享表导致既有工具被
**污染**（套件全绿也测不出）、给结果加"预算/裁剪层"（默认值必须逐字节回退旧行为）、
门禁报红**先定性**（判据 = 检查器的输入集合）、**门禁"在磁盘上"却"不在仓库里"**
（钩子/落点从未被 git 跟踪 ⇒ 新克隆上等于没有门，本机也可能从未真正执行过）、
`text=True` 按 locale 解码（cp936）⇒ 含中文的 `git diff` 管道即崩、
**报错路径的编码崩溃**（`errors="replace"` 产出的 `\ufffd` 再被 GBK 控制台打印 ⇒
崩在"报告门失败"那行，**失败本身不可见**）。
Use when 用户说 "记忆没沉淀"/"小脑失忆"/"没有记忆"/"钩子没生效"/"钩子不报错但没效果"/
"会话开始很慢"/"钩子超时"/"DSH 起不来"/"plugin tree failed"/"启动失败"/
"内存占用高"/"找不到占内存的程序"/"内存没释放"/"不是说常驻吗"/"常驻显存"/
"改了配置没生效"/"重启了还是老行为"、**检索结果被污染**、**新增字段后旧行为变了**、
**门禁红不知是不是自己搞的**、**钩子报错/门禁从没跑过**、**skill apply 被门控拦下/回滚了**，or when 同一组件搜出多份副本、多个 DB 时，
或 **canonical 改完别的宿主还是旧行为**。另含**独立评审执行坑**（reasoning 模型把 max_tokens
全烧在思考上 ⇒ 报告为空；加大预算又撞 MCP 60s 超时，要直连 + flash）。
另含 **Windows ACL 加固把自己锁在门外**（模式 40：`icacls <目录> /inheritance:r` 会**传播到子项** ⇒
只由继承 ACE 组成的子文件被剥成 **0 个 ACE**、连属主都打不开，Node 在 Windows 把它报成
`EPERM: operation not permitted, open`，于是 `/MODEL` 选模型即整进程崩）：
当用户说 "EPERM"/"operation not permitted"/"选模型就崩"/"文件打不开"/"ACL 坏了" 时使用。
另含 **CLI 上下文/用量泄漏**（模式 36：压缩修好了一类累积消息、却修不到被 `continue` 保护的
**第二类** —— 技能目录 `meta.skillCatalog` 由纯并集驱动、只增不减，实测某会话每次请求有半数
上下文是重复目录）：当用户说 "token 消耗异常"/"用量突然翻倍"/"上下文压不下去"/
"会话越跑越贵"/"是不是被盗用了"/"为啥这么费 token" 时使用。
另含**构建产物过期**（模式 41：CRC/RECORD/哈希自检全绿 ≠ 内容现行 —— 判据是产物↔源树逐文件
sha256 对账；wheel/镜像/部署副本可以是很久以前的构建，线上走源码执行时**无症状**）：当用户说
"产物是不是有问题"/"wheel 过期"/"装出来是旧版"/"少了好多模块"/"构建产物没坏吧" 时使用。另含**前缀缓存
churn**（模式 42）：易变块（日期/模型/pwd/env、技能目录）坐在请求前缀头部，一次重写烧掉整段缓存
（实测 churned≈50K token/次、单请求成本当量 2.08× 于无缓存）——当用户说 "缓存不生效"/"prompt cache
一直 miss"/"切个模型就变贵"/"请求成本突然翻倍"/"前缀抖动" 时使用。
另含 **bsk 交还面板/「按住确认」门禁**（模式 43：事件撤销队列计数不平衡 + 粘性抑制 ⇒ UI 100% 隐藏零报错；
settle 只认 keyup ⇒ 误击必过；`[elapsed]` 证据标签 + usage 层可疑线）：当用户说 "交还面板不见了"/"弹窗不显示"/
"误击就交还"/"按住没反应"/"request-help"/"handoff 面板"/"控制权交还" 时使用。
另含 **run-lease holder 便条/锁文件状态**（模式 45：Windows `LockFileEx` 强制区域锁吞掉锁文件
读写 ⇒ holder 便条从没落盘、`run_holder()` 恒空、同进程排队回合报 "session is being run by another
process"，POSIX 建议锁下 Linux CI 全绿）：当用户说 "being run by another process"/"run_holder
为空"/"锁文件写不进去"/"Windows 红 Linux 绿"/"holder 便条" 时使用。
另含 **服务 detached 启动弹出 Windows Terminal 窗口**（模式 46：`DETACHED_PROCESS` 服务无 console
⇒ 后代 spawn 分配新可见 console ⇒ 每 spawn 一弹；`CREATE_NO_WINDOW` 隐藏 console 全后代继承 = 0 弹；
两 flag 不可叠加）：当用户说 "WT 弹窗"/"终端窗口闪"/"窗口闪烁"/"Windows Terminal 弹出"/
"跑测试一直弹窗"/"控制台窗口闪现" 时使用。
另含 **一条缺 `name` 的 tool_call 毒死整个会话**（模式 47：会话 jsonl 里持久化的 assistant `tool_calls[i].function.name=null`，请求逐字回放 ⇒ 每次都被 API 拒 `400/422 missing field name`，该会话永不回话、换模型无效、新会话却正常）：当用户说 "resume 后不回话"/"会话卡住转圈"/"missing name"/"missing field name"/"换个模型也不行"/"这个会话停了" 时使用。
另含 **飞书 bot 收不到消息/发消息没反应**（模式 48：长连接 ws ESTABLISHED + keepalive pong 正常 + 消息服务端 API 可查 + 白名单命中，但 `im.message.receive_v1` 事件**零投递**且零报错零警告——飞书服务端静默丢弃；判别铁证 = card.action.trigger 能到而消息事件不到 ⇒ 缺后台「事件与回调」`im.message.receive_v1` 订阅 + `im:message.p2p_msg:readonly` 权限 + **改配置必须「版本管理与发布」发版才生效**）：当用户说 "发消息没有反应"/"bot 没反应"/"飞书机器人不回话"/"收到消息但没处理"/"审批机器人没反应"/"事件收不到" 时使用。
另含 **计划任务 `RestartOnFailure`「测不到重启」≠ 自启失效**（模式 49：用外部 `Stop-Process -Force` 杀 bridge 去测自启是**方法错误**——Task Scheduler 视任务实例仍在运行、从未进失败终态，`RestartOnFailure` 根本不触发；真实只有两种退出——配置错误 `return 2` 启动即退**不重试**、运行期崩溃 `return 1` 才是该机制针对的失败，且 `lark.ws.Client` 在 daemon 线程无进程内重连、主 `run()` 崩即全灭）：当用户说 "bridge 挂了"/"审批机器人没起来"/"自启没生效"/"重启没生效"/"服务死了不会自己拉起"/"杀掉后不重启"/"崩溃自愈" 时使用。
另含 **飞书 bot「进程活着但每条命令都失败」：app_server RPC 断连无自愈的僵尸 bridge**（模式 50：ws 长连接活着、事件照收，但控制 RPC 已断，`RpcError NOT_CONNECTED` 被 `handle_message` 兜底吞掉只记一条 "command failed"，此后每条命令全灭；修 = `_rpc_request` 只对 `stable_code=NOT_CONNECTED`（provably 未发出）重连+**单次**重试，RESULT_UNKNOWN 原样上抛防审批重复执行；重连去重用 identity 比较折叠并发 waiter，补账放锁外因 `asyncio.Lock` 不可重入）：当用户说 "NOT_CONNECTED"/"Service disconnected"/"command failed"/"审批没反应"/"机器人不回话但进程还在"/"发消息没反应但进程还活着" 时使用。
另含 **lark-oapi SDK 静默丢弃 CARD 帧导致审批按钮 200340**（模式 51：`_handle_data_frame` 对 `MessageType.CARD` 直接 return 不派发 handler 不写 response 帧，飞书客户端超时 3s 后显示"出错了，请稍后重试"（error 200340）；修 = monkey-patch `_handle_data_frame`，CARD 帧走 `_do_without_validation` 派发 handler + 构造 Response 帧写回）：当用户说 "200340"/"出错了请稍后重试"/"点 APPROVE 没反应"/"卡片按钮点了没反应"/"审批卡片超时"/"CARD frame" 时使用。
另含 **中央敏感路径 denylist 被 `file:` URL 形态参数整类绕过**（模式 52：路径型参数提取靠**键名** `_PATH_KEY`（path/file/…/cwd）没有 `url`，且 `_normalize_path` 不剥 `file:` scheme ⇒ `Path("file:///…")` 被当 cwd 相对字面量、26 个凭据 pattern 一个都不命中；修 = **值形状嗅探**——任何键下以 `file:` 开头的字符串都当路径检查（**刻意不加 `url` 键**：fnmatch `*` 跨分隔符 ⇒ `https://…/.env` 会被误拒，朴素方案已被实测证伪）+ `_strip_file_scheme`（urlparse + unquote 防 `%69d_rsa` 百分号编码 + 非本地 netloc 转 UNC + Windows 盘符形态）+ 正负对照成对回归）：当用户说 "file://" 读本地文件/敏感路径被读走/.ssh id_rsa/.env 被 fetch/路径 denylist 绕过/权限放行了不该放的路径 时使用。
另含 **rebase/升级后怀疑「本地成果丢了」的核验与恢复决策**（模式 54：`git diff` 显示旧 hunk/符号消失
≠ 行为丢失——先把旧 hunk 翻译成不变量清单、在新基线找保证同一不变量的行、跑钉住它的测试，三步核验
再决定要不要恢复；同轮排除**断言空转**——断言字符串可能被被测路径之外的来源恒真匹配）：当用户说
"rebase 后功能没了"/"升级后补丁没了"/"核对旧分支改动还在不在"/"cumulative compaction 丢了没"/
"帮我恢复被 rebase 丢掉的代码"/"diff 里符号没了" 时使用。
另含 **长会话升级后压缩失败、resume 再也发不出消息**（模式 55：0.5.0 压缩 `retain`尾部越冲 ⇒ 可压前缀塌成几十 tok ⇒ “must reduce” 恒失败、每轮先压缩再抛错；`-x` 单轮无 usage anchor走估算所以假绿，TUI 同进程第二轮才复发）：当用户说 "Compaction did not reduce"/"压缩失败"/"会话无法延续"/"压缩后发不出消息"/"resume 卡死"/"上下文压缩出了故障" 时使用。
另含 **换模型/指定非 active 供应商的模型报 400 Unsupported model 或 404 model not found**（模式 56：model 与 provider.active 双状态漂移——请求时无 model→provider 归属查表，模型名被发到不认识它的端点；正负对照 = 同配置只换 active，400↔OK 翻转即钉死；修复 = settings.ts 唯一归属调和 fail-open）：当用户说 "Unsupported model"、"model not found"、"换模型报错"、"gpt-oss 报 400"、"指定模型后 404" 时使用。
