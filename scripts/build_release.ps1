# 构建 release 版并把可分发目录装配到 dist\effect-tools。
#
#   .\scripts\build_release.ps1            # 跑测试 + 构建 + 装配
#   .\scripts\build_release.ps1 -SkipTests # 跳过 cargo test
#
# 产物：
#   dist\effect-tools\effect-tools.exe      唯一可执行文件（启动器 / --tool <id> 三形态）
#   dist\effect-tools\bin\...               EROFS 运行库（先跑 scripts\fetch_erofs_runtime.ps1）
#   dist\effect-tools\THIRD_PARTY_NOTICES.md
#   dist\effect-tools\LICENSE
#
# 关于 icacls：DSH 的 workspace 目录带 Low Mandatory Level 标签，从这种目录里启动的
# WebView2 宿主会因为浏览器进程（低完整性）拿不到授权而崩溃（0x80070005 / 0x800700AA）。
# 把 exe 标成 Medium 即可正常运行；这个脚本每次构建后都会自动做一次。
param([switch]$SkipTests)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
Push-Location $project
try {
    if (-not $SkipTests) {
        Write-Output "==> cargo test"
        cargo test --quiet
        if ($LASTEXITCODE -ne 0) { throw "测试失败" }
    }

    Write-Output "==> cargo build --release"
    cargo build --release
    if ($LASTEXITCODE -ne 0) { throw "构建失败" }

    $exe = Join-Path $project "target\release\effect-tools.exe"
    if (-not (Test-Path $exe)) { throw "找不到 $exe" }
    icacls $exe /setintegritylevel Medium | Out-Null

    $dist = Join-Path $project "dist\effect-tools"
    Remove-Item -Recurse -Force $dist -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $dist | Out-Null

    Copy-Item $exe (Join-Path $dist "effect-tools.exe") -Force
    icacls (Join-Path $dist "effect-tools.exe") /setintegritylevel Medium | Out-Null

    foreach ($name in @("THIRD_PARTY_NOTICES.md", "LICENSE", "README.md")) {
        $source = Join-Path $project $name
        if (Test-Path $source) { Copy-Item $source (Join-Path $dist $name) -Force }
    }

    $runtime = Join-Path $project "resources\bin"
    $distBin = Join-Path $dist "bin"
    New-Item -ItemType Directory -Force -Path $distBin | Out-Null
    if (Test-Path $runtime) {
        Get-ChildItem $runtime -File | Where-Object { $_.Extension -ne ".zip" -and $_.Name -ne "README.md" } |
            Copy-Item -Destination $distBin -Force
    }

    $fsck = Join-Path $distBin "fsck.erofs.exe"
    if (-not (Test-Path $fsck)) {
        Write-Warning "dist\bin 里没有 fsck.erofs.exe：EROFS 解析器会提示缺少运行库。先运行 scripts\fetch_erofs_runtime.ps1。"
    }

    $total = (Get-ChildItem $dist -Recurse -File | Measure-Object -Property Length -Sum).Sum
    Write-Output ""
    Write-Output "==> 完成：$dist"
    Get-ChildItem $dist | Select-Object Name, Length
    Write-Output ("总计 {0:N1} MB" -f ($total / 1MB))
} finally {
    Pop-Location
}
