# Windows 计划任务包装脚本：跑一次推送并留下日志
# 用法：powershell -ExecutionPolicy Bypass -File .\deploy\run-windows.ps1
param(
    [string]$Mode = "both",
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot   # feishu-daily-bot 目录
Set-Location $project

if (-not $Python) {
    $Python = if ($env:PYTHON_EXE) { $env:PYTHON_EXE } else { "python" }
}

$logDir = Join-Path $project "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir ("run-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".log")

Write-Host "== 今日信号推送 $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') =="
& $Python "daily_signal_bot.py" --mode $Mode --env-file ".env" 2>&1 |
    Tee-Object -FilePath $logFile

if ($LASTEXITCODE -ne 0) {
    throw "daily_signal_bot.py 退出码 $LASTEXITCODE，详情见 $logFile"
}

# 只保留最近 30 份日志
Get-ChildItem $logDir -Filter "run-*.log" |
    Sort-Object LastWriteTime -Descending |
    Select-Object -Skip 30 |
    Remove-Item -Force -ErrorAction SilentlyContinue

Write-Host "完成，日志：$logFile"
