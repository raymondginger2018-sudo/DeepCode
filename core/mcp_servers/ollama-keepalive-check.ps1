<#
.SYNOPSIS
  qwen2.5:3b 常驻自检脚本 — 确保 Ollama 运行并预热 qwen2.5:3b 驻留内存。

.DESCRIPTION
  1) 检查 Ollama 是否运行（11434 端口探测），未运行则拉起（ollama app.exe --hidden）
  2) 预热模型 qwen2.5:3b（POST /api/generate，keep_alive=-1 显式钉住常驻，不依赖全局配置）
  3) 验证 ollama ps 中该模型 UNTIL=Forever
  4) 结果写入 %LOCALAPPDATA%\OllamaKeepalive\keepalive-check.log

  用途：开机自检。服务自启 ≠ 模型已加载 —— 若 qwen2.5:3b 未预热，
  local 层首次调用会冷加载 ~40s 而卡掉工具层超时(-32001)。
  本脚本开机登录后自动把模型预热进内存，local 层永远热态(~2.7s)。

  -Install 通过 HKCU Run 注册表键注册登录自启（用户级，无需管理员权限，
  与 Ollama 自身的自启方式一致）；-Uninstall 移除。

.PARAMETER Install
  注册登录自启（HKCU\Software\Microsoft\Windows\CurrentVersion\Run → OllamaQwen25Keepalive）。
.PARAMETER Uninstall
  移除该自启项。
.PARAMETER Model
  要检查/预热的模型名，默认 qwen2.5:3b。
.PARAMETER OllamaHost
  Ollama API 地址，默认 http://127.0.0.1:11434

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File ollama-keepalive-check.ps1
  手动跑一次自检（退出码 0=OK, 1=FAIL）。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File ollama-keepalive-check.ps1 -Install
  注册登录自启。
#>
param(
  [switch]$Install,
  [switch]$Uninstall,
  [string]$Model      = 'qwen2.5:3b',
  [string]$OllamaHost = 'http://127.0.0.1:11434'
)

$ErrorActionPreference = 'Stop'

$RunKeyName = 'OllamaQwen25Keepalive'
$LogDir     = Join-Path $env:LOCALAPPDATA 'OllamaKeepalive'
$LogFile    = Join-Path $LogDir 'keepalive-check.log'
$Script     = $PSCommandPath
if (-not $Script) { $Script = $MyInvocation.MyCommand.Path }

function Write-Log {
  param([string]$Msg, [string]$Level = 'INFO')
  $line = '{0} [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Msg
  Add-Content -Path $LogFile -Value $line -Encoding UTF8
  if ($Level -eq 'FAIL')  { Write-Host $line -ForegroundColor Red }
  elseif ($Level -eq 'OK') { Write-Host $line -ForegroundColor Green }
  else                      { Write-Host $line }
}

function Test-OllamaRunning {
  # 快速 TCP 端口探测（1.5s 超时），比 Test-NetConnection 快很多
  try {
    $c = New-Object System.Net.Sockets.TcpClient
    $iar = $c.BeginConnect('127.0.0.1', 11434, $null, $null)
    $ok  = $iar.AsyncWaitHandle.WaitOne(1500)
    if ($ok) { $c.EndConnect($iar) }
    $c.Close()
    return $ok
  } catch { return $false }
}

function Start-OllamaService {
  $app = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama app.exe'
  if (Test-Path $app) {
    Start-Process -FilePath $app -ArgumentList '--hidden' | Out-Null
  } else {
    $exe = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
    if (Test-Path $exe) { Start-Process -FilePath $exe -ArgumentList 'serve' | Out-Null }
    else { throw '未找到 Ollama 可执行文件' }
  }
}

function Invoke-ModelWarmup {
  param([string]$Name)
  $body = @{
    model      = $Name
    prompt     = 'ping'
    stream     = $false
    keep_alive = -1          # 显式钉住常驻（双保险，不依赖全局 OLLAMA_KEEP_ALIVE）
    options    = @{ num_predict = 1 }
  } | ConvertTo-Json -Depth 4
  Invoke-RestMethod -Uri "$OllamaHost/api/generate" -Method Post -Body $body -ContentType 'application/json' -TimeoutSec 120 | Out-Null
}

function Test-ModelResident {
  param([string]$Name)
  $lines = (& ollama ps 2>$null) -split "`r?`n"
  $line  = $lines | Where-Object { $_ -match "^\s*$([regex]::Escape($Name))\b" } | Select-Object -First 1
  if (-not $line) { return $false }
  return ($line -match 'Forever')
}

function Install-Autostart {
  if (-not $Script -or -not (Test-Path $Script)) { throw "无法定位脚本自身路径: $Script" }
  $cmd = "`"$env:WINDIR\System32\WindowsPowerShell\v1.0\powershell.exe`" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`""
  New-Item -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Force | Out-Null
  Set-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name $RunKeyName -Value $cmd
  Write-Log "登录自启已注册 (Run 键 $RunKeyName): $cmd" 'OK'
}

function Uninstall-Autostart {
  $runPath = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
  $existing = Get-ItemProperty -Path $runPath -Name $RunKeyName -ErrorAction SilentlyContinue
  if ($existing) {
    Remove-ItemProperty -Path $runPath -Name $RunKeyName
    Write-Log "登录自启已移除 (Run 键 $RunKeyName)" 'OK'
  } else {
    Write-Host "自启项不存在，无需移除: $RunKeyName"
  }
}

# ── 入口 ──────────────────────────────────────────────
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null

if ($Install)   { Install-Autostart;   exit 0 }
if ($Uninstall) { Uninstall-Autostart; exit 0 }

# 自检主流程
if (-not (Test-OllamaRunning)) {
  Write-Log 'Ollama 未运行，尝试拉起...' 'WARN'
  try {
    Start-OllamaService
  } catch {
    Write-Log "拉起 Ollama 失败: $($_.Exception.Message)" 'FAIL'
    exit 1
  }
  $deadline = (Get-Date).AddSeconds(60)
  while (-not (Test-OllamaRunning) -and (Get-Date) -lt $deadline) { Start-Sleep -Seconds 2 }
}
if (-not (Test-OllamaRunning)) {
  Write-Log 'Ollama 启动失败 / 11434 端口 60s 内未就绪' 'FAIL'
  exit 1
}
Write-Log "Ollama 在线 ($OllamaHost)"

$sw = [System.Diagnostics.Stopwatch]::StartNew()
try {
  Invoke-ModelWarmup -Name $Model
  $sw.Stop()
} catch {
  $sw.Stop()
  Write-Log "模型预热失败: $($_.Exception.Message)" 'FAIL'
  exit 1
}

if (Test-ModelResident -Name $Model) {
  Write-Log "模型 $Model 已常驻 (UNTIL=Forever)，预热耗时 $([math]::Round($sw.Elapsed.TotalSeconds,1))s" 'OK'
  exit 0
} else {
  Write-Log "模型 $Model 未驻留（ollama ps 未见 Forever）" 'FAIL'
  exit 1
}
