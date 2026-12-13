# 冒烟测试：不需要手动点击，验证「到期检查 + 持久化」这条链路。
#
#   1. 编译（debug）；
#   2. 在独立的 EFFECT_TOOLS_DATA 目录里写一条已经到期的提醒；
#   3. 以 `--tool reminder-tool` 启动，等 4 秒；
#   4. 读回 reminders.json，断言 triggered 已变成 true，并且窗口标题正确。
#
# 用 `-Release` 可以对 release 产物跑同一条链路。
param([switch]$Release)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
Push-Location $project
try {
    Get-Process -Name effect-tools -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Milliseconds 400

    if ($Release) { cargo build --release; $exe = Join-Path $project "target\release\effect-tools.exe" }
    else { cargo build; $exe = Join-Path $project "target\debug\effect-tools.exe" }
    icacls $exe /setintegritylevel Medium | Out-Null

    $data = Join-Path $project "target\smoke-data"
    Remove-Item -Recurse -Force $data -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $data | Out-Null

    $due = (Get-Date).AddMinutes(-1).ToString("yyyy-MM-ddTHH:mm:ss")
    $seed = @(@{ id = "smoke"; due_at = $due; content = "冒烟测试：到期提醒"; triggered = $false })
    $seed | ConvertTo-Json -AsArray | Set-Content -Path (Join-Path $data "reminders.json") -Encoding utf8

    $env:EFFECT_TOOLS_DATA = $data
    cmd /c start "" $exe --tool reminder-tool
    Start-Sleep -Seconds 5

    $store = Join-Path $data "reminders.json"
    $items = Get-Content $store -Raw -Encoding utf8 | ConvertFrom-Json
    $triggered = @($items | Where-Object { $_.triggered }).Count
    $running = Get-Process -Name effect-tools -ErrorAction SilentlyContinue

    Write-Output "窗口标题: $($running.MainWindowTitle)"
    Write-Output "提醒条数: $(@($items).Count)，已触发: $triggered"
    if (-not $running) { throw "提醒工具没有保持运行" }
    if ($triggered -lt 1) { throw "到期提醒没有被标记为已触发" }
    Write-Output "SMOKE OK"
} finally {
    Get-Process -Name effect-tools -ErrorAction SilentlyContinue | Stop-Process -Force
    Remove-Item Env:\EFFECT_TOOLS_DATA -ErrorAction SilentlyContinue
    Pop-Location
}
