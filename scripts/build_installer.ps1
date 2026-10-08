param(
    [string]$MakeNsisPath = "",
    [switch]$BundleModel,
    # Iteration build: zlib instead of LZMA solid compression (about 95 s -> a few seconds on the
    # 564 MB payload). Do not ship the result - it is markedly larger.
    [switch]$Fast,
    [string]$ModelCache = "$env:LOCALAPPDATA\effect-tools\models",
    [string]$ModelRepo = "models--Qdrant--bge-small-zh-v1.5",
    # Authenticode signing. Leave all three empty to skip it; see scripts\sign_artefacts.ps1.
    [switch]$Sign,
    [switch]$RequireSign,
    [string]$SignPfx = "",
    [string]$SignPfxPassword = "",
    [string]$SignThumbprint = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$releaseDirectory = Join-Path $root "release\effect-tools"
$installerDirectory = Join-Path $root "installer"
$definition = Join-Path $installerDirectory "effect-tools.nsi"
# Two artefacts: the slim installer downloads the model on first use, the bundled one carries it.
$bundleDirectory = Join-Path $releaseDirectory "tools\knowledge_base\models"
if ($BundleModel) {
    $output = Join-Path $root "installer\output\effect-tools-setup-with-model.exe"
} else {
    $output = Join-Path $root "installer\output\effect-tools-setup.exe"
}

if (-not (Test-Path (Join-Path $releaseDirectory "effect-tools.exe"))) {
    throw "Build release/effect-tools before creating the installer."
}

# ------------------------------------------------------------------ preset model
# The ONNX weights are staged inside the tool's folder so the packaged application finds them
# without any network access; model_store looks there first and copies them into the user cache.
if ($BundleModel) {
    $source = Join-Path $ModelCache $ModelRepo
    if (-not (Test-Path $source)) {
        throw "Preset model not found at $source. Run the knowledge base once to download it, or pass -ModelCache."
    }
    $onnx = Get-ChildItem $source -Recurse -Filter *.onnx -ErrorAction SilentlyContinue
    if (-not $onnx) { throw "No .onnx file inside $source - refusing to build a broken preset." }

    Write-Host "Staging preset model from $source"
    if (Test-Path $bundleDirectory) { Remove-Item $bundleDirectory -Recurse -Force }
    New-Item -ItemType Directory -Force -Path (Split-Path $bundleDirectory) | Out-Null
    Copy-Item $source $bundleDirectory -Recurse -Force

    # Keep the licence text with the weights: MIT for the model, and the repack notice.
    Copy-Item (Join-Path $root "licenses\bge-small-zh-v1.5-MODEL-CARD.md") $bundleDirectory -Force -ErrorAction SilentlyContinue
    Copy-Item (Join-Path $root "THIRD_PARTY_NOTICES.md") $bundleDirectory -Force -ErrorAction SilentlyContinue
    Write-Host ("Preset size: {0:N1} MB" -f ((Get-ChildItem $bundleDirectory -Recurse -File | Measure-Object Length -Sum).Sum / 1MB))
} elseif (Test-Path $bundleDirectory) {
    # Never leak a preset into the slim build.
    Remove-Item $bundleDirectory -Recurse -Force
}

# ------------------------------------------------------------------------ makensis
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
    $arguments = @("/DAPPVERSION=$($versionMatch.Groups[1].Value)")
    if ($BundleModel) { $arguments += "/DBUNDLEMODEL" }
    if ($Fast) { $arguments += "/DFAST" }
    $arguments += $definition
    # Reported, not guessed: makensis is the slow half of a release (measured ~94 s with LZMA
    # and ~67 s with the zlib switch, on a 564 MB payload), so every build records its time.
    $watch = [Diagnostics.Stopwatch]::StartNew()
    & $MakeNsisPath @arguments
    $watch.Stop()
    Write-Host ("makensis finished in {0:N1}s" -f $watch.Elapsed.TotalSeconds)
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

Write-Host ("Built {0} ({1:N2} MB)" -f $output, ((Get-Item $output).Length / 1MB))
if ($Fast) {
    Write-Host "NOTE: -Fast uses zlib compression. This artefact is for testing only; rebuild without -Fast before shipping."
}

# ------------------------------------------------------------------ signing
# Signing is delegated to scripts\sign_artefacts.ps1 so a certificate is configured in exactly one
# place. With -Sign, a missing certificate is an error (a release must not ship unsigned by
# accident); without it, the installer plus the payload executables are signed only if a
# certificate is already configured through ET_SIGN_* - otherwise nothing happens and the script
# says why.
if ($Sign -or $RequireSign) {
    $signer = Join-Path $PSScriptRoot "sign_artefacts.ps1"
    $signArgs = @()
    if ($SignPfx) { $signArgs += @("-PfxPath", $SignPfx) }
    if ($SignPfxPassword) { $signArgs += @("-PfxPassword", $SignPfxPassword) }
    if ($SignThumbprint) { $signArgs += @("-Thumbprint", $SignThumbprint) }
    if ($RequireSign) { $signArgs += "-Require" }
    Write-Host "signing artefacts with scripts\sign_artefacts.ps1"
    & powershell -NoProfile -ExecutionPolicy Bypass -File $signer @signArgs
    if ($LASTEXITCODE -ne 0) {
        throw "sign_artefacts.ps1 failed with exit code $LASTEXITCODE."
    }
} elseif ($env:ET_SIGN_PFX -or $env:ET_SIGN_THUMBPRINT) {
    # A configured certificate is honoured automatically: whoever set the environment wants signed
    # output, and forgetting a switch should not produce an unsigned release.
    $signer = Join-Path $PSScriptRoot "sign_artefacts.ps1"
    Write-Host "signing artefacts (ET_SIGN_* is set)"
    & powershell -NoProfile -ExecutionPolicy Bypass -File $signer
    if ($LASTEXITCODE -ne 0) {
        throw "sign_artefacts.ps1 failed with exit code $LASTEXITCODE."
    }
}
