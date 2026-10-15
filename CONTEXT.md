# DeepCode

DeepCode agent 核心（deepcode-hku）的领域词汇表：权限引擎、执行姿态与密钥卫生的规范用语。只记录术语共识，不记录实现细节。

## Language

### 权限与执行

**Permission mode**:
执行的自治档位，共六档、逐档放宽：`default`、`plan`、`accept_edits`、`auto`、`full_auto`、`bypass`。
_Avoid_: 执行模式、autonomy level、"YOLO 模式"（指 `full_auto` 或 `bypass` 时请直呼其名）

**Permission decision**:
引擎对单次工具调用的三值裁决：`allow`、`ask`、`deny`。
_Avoid_: verdict、"权限结果"

**Access preset**:
产品级执行姿态默认值：`ask` / `read_only` / `full_access`，每个预设是一整组绑定（权限模式 + 沙箱 + 文件范围 + 审批策略）；权限模式只是其中一项，两者不可互称。
_Avoid_: profile、安全级别

**Security profile**:
准入时冻结的执行参数整包（权限模式、规则、沙箱、文件范围、审批策略）；准入后不随配置变动。
_Avoid_: 运行时配置

**Approval policy**:
执行是否允许暂停等待用户显式决定：`on_request` / `never`。它约束 `ask` 如何落地，不参与引擎裁决。
_Avoid_: 确认模式

**Sensitive-path denylist**:
凭据存储（`.ssh`、`.env`、密钥文件等）的常驻否决清单，优先级最高、任何规则都不能放行；只有用户显式确认的 `full_access` 才解除，`bypass` 不解除。
_Avoid_: 受保护路径、blocklist

**Unattended**:
执行期间不可能有审批者应答的状态：审批策略为 `never`，或权限模式为 `full_auto` / `bypass`。与 headless（无交互界面）分属两个维度。
_Avoid_: headless

**Bypass**:
最宽松档位：所有 `ask` 一律按 `allow` 解决；`deny` 裁决与敏感路径否决表仍然有效。
_Avoid_: 自动批准（那是审批器的会话记忆，不是裁决降级）

### 密钥卫生

**Secret allowlist**:
仓库根 `.secrets-allowlist`，一行一条正则，命中的整行豁免密钥扫描。
_Avoid_: whitelist、ignore file

**Scan-ignore marker**:
行尾注释 `# deepcode-scan-ignore`，该行豁免密钥扫描。
_Avoid_: noqa 式抑制

**Match confidence**:
密钥扫描发现的置信分层：`high`（厂商令牌、JWT、PEM 头等形状确凿）与 heuristic（启发式）；门禁可全量判失败、也可只对 `high` 判失败。
_Avoid_: severity、风险等级
