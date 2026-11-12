# 0001. Bypass 在唯一收口点把 ask 降级为 allow，且故意压过 ApprovalPolicy.NEVER

六模式里 `bypass` 是唯一既无人值守、又不挂审批器的档位：`ask` 若原样保留，无人值守运行必因无人应答而 fail-closed 失败。故决策——`bypass` 下所有 `ask` 在 `_apply_approval_policy` 这**单一收口点**降级为 `allow`（理由注明 "downgraded to allow by bypass mode"），且该降级发生在 `ApprovalPolicy.NEVER` 的 fail-closed 检查**之前**，即 bypass 故意压过 never；但 `deny` 裁决永不降级，敏感路径否决表继续生效（仅用户显式确认的 `full_access` 预设解除否决表）。这样选是因为 bypass 的语义是"用户显式要求零打断"，若被 never/审批器牵制则该档位在其目标场景（无人值守自动化）毫无意义；保留 deny 与敏感路径是防止它退化成无防线 YOLO 的底线。

## Considered Options

- **bypass 仅在 `on_request` 下降级，`never` 下维持 fail-closed**——被拒：unattended 环境的审批策略恰恰是 `never`，等于让 bypass 在目标场景失效。
- **bypass 连 `deny` 一起放行**——被拒：取消最后一道防线，敏感凭据将无人可挡。
- **降级分散在各消费端处理**——被拒：必须单一收口点，便于审计"哪些 ask 曾被降级"。
