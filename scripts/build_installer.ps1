# 打包 NSIS 安装程序。
#
#   .\scripts\build_installer.ps1                 # 正式包：dist\effect-tools-setup.exe（需要管理员权限安装）
#   .\scripts\build_installer.ps1 -TestMode       # 测试包：装到 %LOCALAPPDATA%，不需要 UAC
#   .\scripts\build_installer.ps1 -SkipBuild      # 复用已有 dist\effect-tools
#
# 依赖：makensis（NSIS 3.x）。脚本按 PATH、Program Files 的标准位置依次查找。
param(
    [switch]$TestMode,
    [switch]$SandboxSafe,
    [switch]$SkipBuild,
    [switch]$Fast
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$dist = Join-Path $project "dist"
$payload = Join-Path $dist "effect-tools"

function Find-Makensis {
    $onPath = Get-Command makensis -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    foreach ($candidate in @(
            "$env:ProgramFiles\NSIS\makensis.exe",
            "${env:ProgramFiles(x86)}\NSIS\makensis.exe",
            "$env:LOCALAPPDATA\Programs\NSIS\makensis.exe"
        )) {
        if (Test-Path $candidate) { return $candidate }
    }
    throw "找不到 makensis.exe：请安装 NSIS 3.x（https://nsis.sourceforge.io/），或把它放进 PATH。"
}

Push-Location $project
try {
    if (-not $SkipBuild) {
        & (Join-Path $PSScriptRoot "build_release.ps1")
    }
    if (-not (Test-Path (Join-Path $payload "effect-tools.exe"))) {
        throw "缺少 $payload\effect-tools.exe：先运行 scripts\build_release.ps1"
    }

    $version = (Get-Content (Join-Path $project "tauri.conf.json") -Raw | ConvertFrom-Json).version
    if (-not $version) { $version = "2.0.0" }

    # NSIS 3 只有在文件带 UTF-8 BOM 时才按 UTF-8 解析；脚本里有中文，缺 BOM 会报
    # "Bad text encoding"。编辑器/补丁工具可能把 BOM 弄掉，这里每次构建前补一次。
    $nsi = Join-Path $project "installer\effect-tools.nsi"
    $bytes = [System.IO.File]::ReadAllBytes($nsi)
    $hasBom = $bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF
    if (-not $hasBom) {
        $text = [System.IO.File]::ReadAllText($nsi, [System.Text.Encoding]::UTF8)
        [System.IO.File]::WriteAllText($nsi, $text, (New-Object System.Text.UTF8Encoding($true)))
    }

    $makensis = Find-Makensis
    Write-Output "==> makensis $makensis"
    Write-Output "==> 版本 $version$(if ($TestMode) { '（测试模式：装到 %LOCALAPPDATA%，不写 HKLM）' } else { '' })"

    $arguments = @("/V2", "/DAPPVERSION=$version")
    if ($TestMode -or $SandboxSafe) { $arguments += "/DTESTMODE" }
    if ($SandboxSafe) {
        # 受限环境（DSH 沙箱）里子进程只能写 workspace：快捷方式改放安装目录、跳过注册表，
        # 用来验证解包与卸载链路。正式包不带这个开关。
        $arguments += "/DSANDBOXSAFE"
    }
    if ($Fast) { $arguments += "/DFAST" }
    $arguments += "effect-tools.nsi"

    Push-Location (Join-Path $project "installer")
    try {
        & $makensis @arguments
        if ($LASTEXITCODE -ne 0) { throw "makensis 失败（exit $LASTEXITCODE）" }
    } finally {
        Pop-Location
    }

    $setupName = if ($TestMode -or $SandboxSafe) { "effect-tools-setup-test.exe" } else { "effect-tools-setup.exe" }
    $setup = Join-Path $dist $setupName
    if (-not (Test-Path $setup)) { throw "没有生成 $setup" }

    $hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
    Set-Content -Path "$setup.sha256" -Value "$hash  $setupName" -Encoding ascii

    $info = (Get-Item $setup).VersionInfo
    Write-Output ""
    Write-Output "==> 完成：$setup"
    Write-Output ("    大小：{0:N2} MB" -f ((Get-Item $setup).Length / 1MB))
    Write-Output "    版本资源：$($info.ProductName) $($info.ProductVersion) / $($info.CompanyName)"
    Write-Output "    SHA-256：$hash"
} finally {
    Pop-Location
}
