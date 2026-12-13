# 下载 EROFS 运行库到 resources\bin。
#
# EROFS 解析器本身不含解包引擎，它调用第三方 `fsck.erofs.exe`；这个脚本从
# affggh/erofs-utils-cygwin 的 1.4-dirty release 下载 Cygwin 版工具集并解压。
# 需要 GitHub CLI（gh）已登录，或能访问 github.com。
param(
    [string]$Tag = "1.4-dirty",
    [string]$Repo = "affggh/erofs-utils-cygwin",
    [string]$Asset = "erofs-utils_affggh_cygwin64_dynamic.zip"
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$bin = Join-Path $project "resources\bin"
New-Item -ItemType Directory -Force -Path $bin | Out-Null

$zip = Join-Path $bin $Asset
if (-not (Test-Path $zip)) {
    Write-Output "下载 $Repo@$Tag/$Asset …"
    gh release download $Tag -R $Repo -p $Asset -D $bin --clobber
}
Expand-Archive -Path $zip -DestinationPath $bin -Force
Remove-Item $zip -Force

$need = @("fsck.erofs.exe", "cygwin1.dll")
foreach ($name in $need) {
    if (-not (Test-Path (Join-Path $bin $name))) { throw "解压后缺少 $name" }
}
Get-ChildItem $bin | Select-Object Name, Length
Write-Output "EROFS 运行库就绪：$bin"
