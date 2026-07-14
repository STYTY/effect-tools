param(
    [string]$MakeNsisPath = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$releaseDirectory = Join-Path $root "release\effect-tools"
$installerDirectory = Join-Path $root "installer"
$definition = Join-Path $installerDirectory "effect-tools.nsi"
$output = Join-Path $root "installer\output\effect-tools-setup.exe"

if (-not (Test-Path (Join-Path $releaseDirectory "effect-tools.exe"))) {
    throw "Build release/effect-tools before creating the installer."
}

if (-not $MakeNsisPath) {
    $command = Get-Command "makensis.exe" -ErrorAction SilentlyContinue
    if ($command) {
        $MakeNsisPath = $command.Source
    }
}

if (-not $MakeNsisPath) {
    $candidates = @(
        (Join-Path ${env:ProgramFiles(x86)} "NSIS\makensis.exe"),
        (Join-Path $env:ProgramFiles "NSIS\makensis.exe")
    )
    $MakeNsisPath = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}

if (-not $MakeNsisPath -or -not (Test-Path $MakeNsisPath)) {
    throw "NSIS compiler (makensis.exe) was not found."
}

$pyproject = Get-Content -Raw (Join-Path $root "pyproject.toml")
$versionMatch = [regex]::Match($pyproject, '(?m)^version\s*=\s*"([^"]+)"')
if (-not $versionMatch.Success) {
    throw "Unable to read the application version from pyproject.toml."
}

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $output) | Out-Null
Push-Location $installerDirectory
try {
    & $MakeNsisPath "/DAPPVERSION=$($versionMatch.Groups[1].Value)" $definition
    if ($LASTEXITCODE -ne 0) {
        throw "NSIS failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}
if (-not (Test-Path $output)) {
    throw "Installer was not created at $output."
}

Write-Host "Built $output"
