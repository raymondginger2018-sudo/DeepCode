<#
.SYNOPSIS
  self-harness 自改进循环的 PowerShell 包装 (P0-1 落地入口)。

.DESCRIPTION
  只做三件事, 逻辑全在 scripts/self_harness_loop.py:
    1. 钉 UTF-8 (GBK 控制台会把中文报告打崩 —— 见 deepcode-repair 模式 1);
    2. 解释器解析 (本机 PATH 的 `python` 是 Windows Store 桩, 直接用会
       "Python was not found"; 优先 py 启动器, 再 python3/python, 最后
       回落到小脑同款 Python);
    3. effort 切换 (SKILL.md 232 行): 自我修改任务开思考、日常执行关思考。
       值走 meta_evolver_config.json 的 strategy.thinking (typed config,
       脚本永不自写配置), 这里只负责把选择传下去。

  退出码透传: 0=正常(含无事可做) 2=配置/依赖错误 3=熔断或保留门停机
  (计划任务据此判断是否需要人工介入, 不要在包装里吞掉)。

.EXAMPLE
  .\scripts\self_harness_loop.ps1                 # 默认跑一轮 run
  .\scripts\self_harness_loop.ps1 run --no-llm    # 离线模式 (不调本地模型)
  .\scripts\self_harness_loop.ps1 status
  .\scripts\self_harness_loop.ps1 meta-propose
  .\scripts\self_harness_loop.ps1 -Effort task run   # 日常执行: 关思考
#>
[CmdletBinding()]
param(
    # 位置参数放最前: `powershell -File x.ps1 status` 会把 status 绑到第一个
    # 位置参数, 若 Effort 排在前面它会被 ValidateSet 打回 (实测 rc=1)。
    [Parameter(Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$LoopArgs = @(),
    # self-modify = 自我修改 (思考开, 默认, 读 config); task = 日常执行 (思考关)
    [ValidateSet("self-modify", "task")]
    [string]$Effort = "self-modify"
)

$ErrorActionPreference = "Stop"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"
# effort → 思考开关 (只影响本进程; 不改 config 文件 —— meta.self_edit_config=false)
$env:DEEPCODE_SELF_HARNESS_THINKING = if ($Effort -eq "task") { "off" } else { "on" }

$py = $null
$pyArgs = @()
if (Get-Command py -ErrorAction SilentlyContinue) {
    $py = "py"; $pyArgs = @("-3")
} elseif (Get-Command python3 -ErrorAction SilentlyContinue) {
    $py = "python3"
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $py = "python"
} else {
    # 小脑同款解释器 (3.14), 路径里有空格必须走数组调用
    $fallback = Join-Path $env:LOCALAPPDATA "Python\pythoncore-3.14-64\python.exe"
    if (Test-Path $fallback) { $py = $fallback } else {
        Write-Error "找不到可用的 Python 解释器 (py / python3 / python / $fallback)"
        exit 2
    }
}

$script = Join-Path $PSScriptRoot "self_harness_loop.py"
if (-not (Test-Path $script)) {
    Write-Error "缺少 $script"
    exit 2
}

if ($LoopArgs.Count -eq 0) { $LoopArgs = @("run") }
& $py @pyArgs $script @LoopArgs
exit $LASTEXITCODE
