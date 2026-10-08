# Sign a built artefact with Authenticode, so Windows stops calling it "unknown publisher".
#
# Why this file exists and why it does nothing by default
# ------------------------------------------------------
# The "unknown publisher" / SmartScreen warning on an installer is not something the installer
# script can decide: Windows shows it because the file carries no Authenticode signature, and only
# a code-signing certificate issued by a trusted CA can change that. That certificate has to be
# bought and identity-verified, so it cannot be committed here and this script cannot invent one.
#
# What this script does is make signing a configuration step instead of a coding step: point it at
# a certificate and every release artefact gets signed, with a timestamp so the signature outlives
# the certificate. Run it with no certificate configured and it says so and exits 0, so the release
# pipeline keeps working for unsigned builds.
#
# Usage
# -----
#   # A .pfx file (typical for CI, where the file comes from a secret)
#   .\scripts\sign_artefacts.ps1 -PfxPath C:\secrets\codesign.pfx -PfxPassword $env:ET_SIGN_PFX_PASSWORD
#
#   # A certificate already installed in the user or machine store
#   .\scripts\sign_artefacts.ps1 -Thumbprint 0123456789ABCDEF...
#
#   # Several files at once
#   .\scripts\sign_artefacts.ps1 -PfxPath codesign.pfx -PfxPassword pw -Path a.exe, b.exe
#
# Environment fallbacks (so CI needs no command-line edits):
#   ET_SIGN_PFX           path to a .pfx
#   ET_SIGN_PFX_PASSWORD  its password
#   ET_SIGN_THUMBPRINT    certificate thumbprint from the Windows store
#   ET_SIGN_TIMESTAMP     timestamp server URL (default DigiCert)
#
# Verify afterwards with:
#   Get-AuthenticodeSignature .\installer\output\effect-tools-setup.exe | Format-List

param(
    [string[]]$Path = @(),
    [string]$PfxPath = $env:ET_SIGN_PFX,
    [string]$PfxPassword = $env:ET_SIGN_PFX_PASSWORD,
    [string]$Thumbprint = $env:ET_SIGN_THUMBPRINT,
    [string]$TimestampUrl = "",
    [string]$SignToolPath = "",
    # A release must not silently ship unsigned: -Require turns "no certificate" into a failure.
    [switch]$Require
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
if (-not $TimestampUrl) {
    $TimestampUrl = if ($env:ET_SIGN_TIMESTAMP) { $env:ET_SIGN_TIMESTAMP } else { "http://timestamp.digicert.com" }
}

# Default targets: both installers, the executables, and the uninstaller-bearing payload.
if (-not $Path -or $Path.Count -eq 0) {
    $Path = @(
        (Join-Path $root "installer\output\effect-tools-setup.exe"),
        (Join-Path $root "installer\output\effect-tools-setup-with-model.exe"),
        (Join-Path $root "release\effect-tools\effect-tools.exe"),
        (Join-Path $root "release\effect-tools\tools\erofs_parser\erofs-parser.exe"),
        (Join-Path $root "release\effect-tools\tools\reminder\reminder-tool.exe"),
        (Join-Path $root "release\effect-tools\tools\knowledge_base\knowledge-base.exe")
    )
}

$targets = @($Path | Where-Object { $_ -and (Test-Path $_) })
if (-not $targets) {
    Write-Host "sign: nothing to sign (no artefacts found yet)."
    exit 0
}

# ---------------------------------------------------------------- locate signtool
function Find-SignTool {
    if ($SignToolPath -and (Test-Path $SignToolPath)) { return $SignToolPath }
    $command = Get-Command "signtool.exe" -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $kits = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    if (Test-Path $kits) {
        # Prefer x64 on a 64-bit host; the SDK ships every architecture side by side.
        $candidate = Get-ChildItem $kits -Recurse -Filter "signtool.exe" -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -match '\\x64\\' } |
            Sort-Object FullName -Descending | Select-Object -First 1
        if ($candidate) { return $candidate.FullName }
    }
    return ""
}

# ---------------------------------------------------------------- decide the credential
$signArgs = @()
$credential = ""
if ($PfxPath) {
    if (-not (Test-Path $PfxPath)) { throw "sign: certificate file not found: $PfxPath" }
    if (-not $PfxPassword) {
        throw "sign: -PfxPassword (or ET_SIGN_PFX_PASSWORD) is required for a .pfx certificate."
    }
    $signArgs += @("/f", $PfxPath, "/p", $PfxPassword)
    $credential = "pfx:$PfxPath"
} elseif ($Thumbprint) {
    # /sha1 selects a certificate already installed in the store; no password travels on the
    # command line, which is why this form is preferable on a developer machine.
    $signArgs += @("/sha1", ($Thumbprint -replace '\s', ''))
    $credential = "thumbprint:$Thumbprint"
} else {
    $message = @(
        "sign: no code-signing certificate configured - the artefacts stay unsigned.",
        "      Windows will keep showing 'unknown publisher' / SmartScreen on them.",
        "      To fix that, obtain a code-signing certificate and then either:",
        "        .\scripts\sign_artefacts.ps1 -PfxPath <file.pfx> -PfxPassword <password>",
        "        .\scripts\sign_artefacts.ps1 -Thumbprint <cert thumbprint>",
        "      or set ET_SIGN_PFX + ET_SIGN_PFX_PASSWORD (or ET_SIGN_THUMBPRINT) in CI."
    )
    if ($Require) {
        $message | ForEach-Object { Write-Host $_ }
        throw "sign: -Require was given but no certificate is configured."
    }
    $message | ForEach-Object { Write-Host $_ }
    exit 0
}

$signtool = Find-SignTool
if (-not $signtool) {
    throw "sign: signtool.exe not found. Install the Windows SDK (Signing Tools) or pass -SignToolPath."
}

Write-Host "sign: using $signtool"
Write-Host "sign: credential $credential"
Write-Host "sign: timestamp $TimestampUrl"

# ---------------------------------------------------------------- sign
$failed = @()
foreach ($target in $targets) {
    $item = Get-Item $target
    Write-Host ("sign: {0} ({1:N2} MB)" -f $item.Name, ($item.Length / 1MB))
    # /fd sha256 is the modern digest; /td + /tr produce an RFC 3161 timestamp, which keeps the
    # signature verifiable after the certificate itself expires.
    & $signtool sign /fd sha256 /td sha256 /tr $TimestampUrl @signArgs $item.FullName
    if ($LASTEXITCODE -ne 0) {
        $failed += $item.Name
        Write-Host ("sign: FAILED for {0} (signtool exit {1})" -f $item.Name, $LASTEXITCODE)
    }
}

if ($failed.Count -gt 0) {
    throw ("sign: signing failed for: " + ($failed -join ", "))
}

Write-Host "sign: verifying"
foreach ($target in $targets) {
    $signature = Get-AuthenticodeSignature $target
    Write-Host ("sign: {0} -> {1}" -f (Split-Path -Leaf $target), $signature.Status)
}
Write-Host "sign: done"
