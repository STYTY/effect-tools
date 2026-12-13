# 开发用：编译 → 修正完整性标签 → 关掉旧实例 → 后台启动。
#
# 为什么需要 icacls：DSH 的 workspace 目录带 Low Mandatory Level 标签，
# WebView2 的浏览器进程是低完整性进程，被这个标签挡住会直接崩溃
# （WindowsError 0x80070005 / 0x800700AA）。把可执行文件标成 Medium 即可正常运行。
param(
    [string[]]$ToolArgs = @(),
    [switch]$Release
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
Push-Location $project
try {
    # 先关掉旧实例：Windows 不允许覆盖正在运行的可执行文件。
    Get-Process -Name effect-tools -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Milliseconds 500

    if ($Release) {
        cargo build --release
        $exe = Join-Path $project "target\release\effect-tools.exe"
    } else {
        cargo build
        $exe = Join-Path $project "target\debug\effect-tools.exe"
    }
    if (-not (Test-Path $exe)) { throw "构建失败：找不到 $exe" }

    icacls $exe /setintegritylevel Medium | Out-Null

    if ($ToolArgs.Count -gt 0) {
        cmd /c start "" $exe @ToolArgs
    } else {
        cmd /c start "" $exe
    }
    Start-Sleep -Seconds 3
    $running = Get-Process -Name effect-tools -ErrorAction SilentlyContinue
    if ($running) {
        Write-Output "RUNNING $($running.Id) $($running.MainWindowTitle)"
    } else {
        Write-Output "FAILED: 进程已退出，检查输出"
    }
} finally {
    Pop-Location
}
