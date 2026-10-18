# Build a fully portable (onedir) release of effect-tools.
#
# Why onedir: the repository's default build is PyInstaller --onefile, which unpacks itself into
# %TEMP% at every launch. On this machine the temp directory cannot be created outside the
# session workspace (PyInstaller reports "Could not create temporary directory!"), so a onefile
# build only shows an Error dialog. An onedir build runs straight from its folder.
#
# Why the switches exist (measured): a full build is four PyInstaller runs plus assembly and a
# WMI launch check. Rebuilding one tool cost ~120 s, and the shipping installer another ~94 s,
# so iterating on a single UI file used to cost several minutes of work that had nothing to do
# with the change. Hence:
#   -Only <names>   rebuild just the tools you touched
#   -SkipVerify     skip the WMI window launches (they also pop windows on the desktop)
#   -Clean          wipe the stage and use PyInstaller --clean (slow; use for shipping)
#   -ExtraTools <dir>  copy <dir>\* into release\effect-tools\tools\ (imported tools; see below)
# Staleness is decided by hashing each tool's sources, so a plain re-run rebuilds nothing.
#
# This is the maintained script; it used to live outside the repository with the checkout path
# baked into it. Every path now derives from $PSScriptRoot (the repository root is its parent),
# so it runs on a CI runner and on any checkout - see .github/workflows/release.yml.
#
# NOTE: keep $ErrorActionPreference at 'Continue'. PowerShell 5.1 turns a native command's
# stderr into ErrorRecords, so 'Stop' would abort on PyInstaller's ordinary INFO lines.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

# Arguments are read from $args rather than a param() block, because param() has to be the very
# first statement of a script and the settings above must run first.
$ArgList = $args
function Get-ArgValue {
    param([string]$Name, [string[]]$Source)
    for ($i = 0; $i -lt $Source.Count; $i++) {
        if ($Source[$i] -ieq $Name -and ($i + 1) -lt $Source.Count) { return $Source[$i + 1] }
    }
    return $null
}
$OnlyList   = (Get-ArgValue '-Only' $ArgList) -split ',' | Where-Object { $_ } | ForEach-Object { $_.Trim() }
$SkipVerify = $ArgList -contains '-SkipVerify'
$DoClean    = $ArgList -contains '-Clean'
# -ExtraTools <dir> folds locally imported tools into the payload. <dir> is the directory that
# holds one folder per imported tool (each with tool.json), normally
# %LOCALAPPDATA%\effect-tools\tools. Absent: nothing changes.
$ExtraTools = Get-ArgValue '-ExtraTools' $ArgList

# A release step must go red when a tool fails, and "powershell -File x.ps1" does not reliably
# translate an unhandled throw into a non-zero exit code (measured: a run that threw "main app dir
# missing" still ended with exit 0). Hence an explicit exit(1) rather than relying on the throw.
trap {
    Write-Output "FATAL: $($_.Exception.Message)"
    Write-Output ($_.ScriptStackTrace)
    exit 1
}

# The repository root is the parent of scripts\. Nothing below may assume an absolute path: CI
# checks the repository out somewhere else entirely.
$root   = Split-Path -Parent $PSScriptRoot
# --distpath release plus --name effect-tools yields release\effect-tools, which is exactly the
# directory installer\effect-tools.nsi packs (File /r "..\release\effect-tools\*").
$out    = Join-Path $root 'release'
$stage  = Join-Path $root 'build\portable-stage'
$work   = Join-Path $root 'build\portable-work'
# Programmatically generated icon set (see scripts\make_icons.py).
$icons  = Join-Path $root 'assets\icons'
$cacheFile = Join-Path $root 'build\.build-cache.json'
$timingFile = Join-Path $root 'build\last-build.json'

# ---------------------------------------------------------------- interpreter discovery
# On this machine the tools live in .venv. A CI runner has no .venv at all: actions/setup-python
# puts a plain 'python' on PATH, so fall back to $env:PYTHON and then to the 'py -3' launcher.
# Each candidate is probed once so a half-configured environment fails here with a readable
# message instead of four identical PyInstaller crashes.
function Get-PythonCommand {
    $candidates = @()
    $venvPython = Join-Path $root '.venv\Scripts\python.exe'
    if (Test-Path $venvPython) { $candidates += , @($venvPython) }
    if ($env:PYTHON) { $candidates += , @($env:PYTHON) }
    $onPath = Get-Command 'python' -ErrorAction SilentlyContinue
    if ($onPath) { $candidates += , @($onPath.Source) }
    $launcher = Get-Command 'py' -ErrorAction SilentlyContinue
    if ($launcher) { $candidates += , @($launcher.Source, '-3') }

    $failures = New-Object System.Collections.Generic.List[string]
    foreach ($candidate in $candidates) {
        $exe = $candidate[0]
        $lead = @()
        if ($candidate.Count -gt 1) { $lead = $candidate[1..($candidate.Count - 1)] }
        $probe = @($lead) + @('-c', 'import PyInstaller, sys; print(sys.executable)')
        $version = & $exe @probe 2>&1 | Select-Object -Last 1
        if ($LASTEXITCODE -eq 0) {
            # Write-Host, not Write-Output: everything this function emits on the success pipeline
            # becomes its return value, and a stray line makes $pythonExe the whole banner (which
            # failed with "The term '    python: C:\...' is not recognized").
            Write-Host "    python: $exe $($lead -join ' ')  ($version)"
            return , @($candidate)
        }
        $failures.Add("$exe $($lead -join ' ') -> $version")
    }
    throw "No Python with PyInstaller available. Tried:`n    $($failures -join "`n    ")"
}

$python = Get-PythonCommand
$pythonExe = $python[0]
$pythonLead = @()
if ($python.Count -gt 1) { $pythonLead = $python[1..($python.Count - 1)] }

New-Item -ItemType Directory -Force -Path $out, $stage, $work | Out-Null

# ---------------------------------------------------------------- staleness tracking
$cache = @{}
if ((Test-Path $cacheFile) -and -not $DoClean) {
    try { (Get-Content $cacheFile -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $cache[$_.Name] = $_.Value } } catch { $cache = @{} }
}

function Get-TreeHash {
    param([string[]]$Directories, [string[]]$Extra = @())
    # Hash every source file plus the build arguments: a flag change must invalidate the cache.
    $lines = New-Object System.Collections.Generic.List[string]
    foreach ($directory in $Directories) {
        if (-not (Test-Path $directory)) { continue }
        Get-ChildItem $directory -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension -in '.py', '.json', '.toml', '.ico', '.png', '.md' -and $_.FullName -notmatch '\\build\\|\\release\\|__pycache__' } |
            Sort-Object FullName | ForEach-Object {
                $hash = (Get-FileHash $_.FullName -Algorithm SHA256).Hash
                $lines.Add("$($_.FullName)|$hash")
            }
    }
    foreach ($item in $Extra) { $lines.Add("arg|$item") }
    $joined = [string]::Join("`n", $lines)
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($joined)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    return ([System.BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').Substring(0, 32).ToLower()
}

$script:Stages = New-Object System.Collections.Generic.List[object]

function Invoke-Build {
    param([string]$Name, [string]$Entry, [string]$Paths, [string]$DistPath,
          [string[]]$Extra = @(), [string[]]$Sources = @(), [string]$OutputProbe = '')
    Write-Output "=== PyInstaller --onedir : $Name ==="

    if ($OnlyList -and ($OnlyList -notcontains $Name)) {
        Write-Output "    skipped (not in -Only)"
        $script:Stages.Add(@{ stage = $Name; seconds = 0; skipped = $true; reason = 'not-requested' })
        return
    }

    $signature = Get-TreeHash -Directories $Sources -Extra (@($Entry, $Paths, $DistPath) + $Extra)
    $outputExists = if ($OutputProbe) { Test-Path $OutputProbe } else { $true }
    if (-not $DoClean -and $outputExists -and $cache[$Name] -eq $signature) {
        Write-Output "    skipped (sources unchanged, hash $($signature.Substring(0,8)))"
        $script:Stages.Add(@{ stage = $Name; seconds = 0; skipped = $true; reason = 'unchanged' })
        return
    }

    $log = Join-Path $work "$Name-build.log"
    # Splat with an empty array, never $null: splatting $null is an error in PowerShell 5.1.
    $clean = @()
    if ($DoClean) { $clean = @('--clean') }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    & $pythonExe @pythonLead -m PyInstaller --noconfirm @clean --windowed --onedir `
        --name $Name --distpath $DistPath --workpath (Join-Path $work $Name) `
        --specpath $work --paths $Paths @Extra $Entry *> $log
    $code = $LASTEXITCODE
    $watch.Stop()
    Get-Content $log -Tail 2 -ErrorAction SilentlyContinue | ForEach-Object { Write-Output "    $_" }
    if ($code -ne 0) {
        # The tail of the log is the only place PyInstaller says why, and a CI runner throws the
        # whole step away - print enough of it to diagnose without downloading an artifact.
        Write-Output "---- last 40 lines of $log ----"
        Get-Content $log -Tail 40 -ErrorAction SilentlyContinue | ForEach-Object { Write-Output "    $_" }
        throw "PyInstaller failed for $Name (exit $code)"
    }
    Write-Output ("    built in {0:N1}s" -f $watch.Elapsed.TotalSeconds)
    $cache[$Name] = $signature
    $script:Stages.Add(@{ stage = $Name; seconds = [math]::Round($watch.Elapsed.TotalSeconds, 1); skipped = $false })
}

$totalWatch = [Diagnostics.Stopwatch]::StartNew()

Invoke-Build -Name 'effect-tools' -Entry (Join-Path $root 'src\effect_tools\__main__.py') `
    -Paths (Join-Path $root 'src') -DistPath $out -Sources @((Join-Path $root 'src'), (Join-Path $root 'assets\icons')) `
    -OutputProbe (Join-Path $out 'effect-tools\effect-tools.exe') `
    -Extra @('--icon', (Join-Path $icons 'effect-tools.ico'), '--add-data', ((Join-Path $icons '') + ';assets/icons'), '--add-data', ((Join-Path $root 'pyproject.toml') + ';.'))
Invoke-Build -Name 'erofs-parser' -Entry (Join-Path $root 'tools\erofs_parser\erofs_parser\__main__.py') `
    -Paths (Join-Path $root 'tools\erofs_parser') -DistPath (Join-Path $stage 'erofs') `
    -Sources @((Join-Path $root 'tools\erofs_parser'), (Join-Path $root 'assets\icons')) `
    -OutputProbe (Join-Path $stage 'erofs\erofs-parser\erofs-parser.exe') `
    -Extra @('--icon', (Join-Path $icons 'erofs-parser.ico'), '--add-data', ((Join-Path $icons '') + ';assets/icons'), '--add-data', ((Join-Path $root 'pyproject.toml') + ';.'))
Invoke-Build -Name 'reminder-tool' -Entry (Join-Path $root 'tools\reminder\reminder_tool\__main__.py') `
    -Paths (Join-Path $root 'tools\reminder') -DistPath (Join-Path $stage 'reminder') `
    -Sources @((Join-Path $root 'tools\reminder'), (Join-Path $root 'assets\icons')) `
    -OutputProbe (Join-Path $stage 'reminder\reminder-tool\reminder-tool.exe') `
    -Extra @('--icon', (Join-Path $icons 'reminder-tool.ico'), '--add-data', ((Join-Path $icons '') + ';assets/icons'), '--add-data', ((Join-Path $root 'pyproject.toml') + ';.'))
# The knowledge base needs onnxruntime/fastembed native data collected explicitly.
Invoke-Build -Name 'knowledge-base' -Entry (Join-Path $root 'tools\knowledge_base\knowledge_base\__main__.py') `
    -Paths (Join-Path $root 'tools\knowledge_base') -DistPath (Join-Path $stage 'knowledge') `
    -Sources @((Join-Path $root 'tools\knowledge_base'), (Join-Path $root 'assets\icons')) `
    -OutputProbe (Join-Path $stage 'knowledge\knowledge-base\knowledge-base.exe') `
    -Extra @('--collect-all', 'fastembed', '--collect-all', 'sqlite_vec', '--copy-metadata', 'fastembed', '--copy-metadata', 'onnxruntime', '--icon', (Join-Path $icons 'knowledge-base.ico'), '--add-data', ((Join-Path $icons '') + ';assets/icons'))

$cache | ConvertTo-Json | Set-Content -Path $cacheFile -Encoding UTF8

$appDir = Join-Path $out 'effect-tools'
if (-not (Test-Path (Join-Path $appDir 'effect-tools.exe'))) { throw "main app dir missing: $appDir" }

# ---------------------------------------------------------------- imported (extra) tools
# -ExtraTools <dir> copies <dir>\* into release\effect-tools\tools\ *before* the installer packs
# the tree. The launcher already reads <install>\tools\<name>\tool.json, which is exactly the
# layout import_tool writes under <data>\tools, so a re-run of this script with
#   -ExtraTools "$env:LOCALAPPDATA\effect-tools\tools"
# makes every locally imported tool part of the portable payload and the NSIS installer
# (installer\effect-tools.nsi already does `File /r "..\release\effect-tools\*"`). Without the
# switch the payload is exactly what it was before - no directory is created, nothing is copied.
#
# Tools are copied, not pruned: the main prune excludes tools\*, and the per-tool prune below only
# walks the three built-in tools, so an imported tool keeps every file it shipped with (DLLs,
# data, __main__.py).
if ($ExtraTools) {
    $extraPath = $ExtraTools
    if (-not [System.IO.Path]::IsPathRooted($extraPath)) {
        $extraPath = Join-Path (Get-Location).Path $extraPath
    }
    if (-not (Test-Path $extraPath -PathType Container)) {
        throw "-ExtraTools directory not found: $extraPath"
    }
    $extraChildren = @(Get-ChildItem $extraPath -Directory | Where-Object { -not $_.Name.StartsWith('.') })
    $manifested = @($extraChildren | Where-Object { Test-Path (Join-Path $_.FullName 'tool.json') })
    if ($manifested.Count -eq 0) {
        throw "-ExtraTools: no tool.json found in any folder under $extraPath; expected <dir>\<name>\tool.json"
    }
    $toolsDir = Join-Path $appDir 'tools'
    New-Item -ItemType Directory -Force -Path $toolsDir | Out-Null
    # A tool whose folder name collides with a built-in tool would merge into it (Copy-Item
    # -Recurse -Force) and silently corrupt the payload. Imported tool folders always carry a
    # tool.json; the three built-in folders never do, so that is the test.
    foreach ($dir in $manifested) {
        $target = Join-Path $toolsDir $dir.Name
        if ((Test-Path $target) -and -not (Test-Path (Join-Path $target 'tool.json'))) {
            throw "-ExtraTools: '$($dir.Name)' would overwrite the built-in tool at $target"
        }
    }
    Copy-Item (Join-Path $extraPath '*') $toolsDir -Recurse -Force
    Write-Output ("=== extra tools: {0} tool(s) copied from {1} ===" -f $manifested.Count, $extraPath)
    foreach ($dir in $manifested) { Write-Output ("    + tools\{0}" -f $dir.Name) }
} else {
    Write-Output "=== extra tools: none (-ExtraTools not given) ==="
}

# ---------------------------------------------------------------- payload prune
# PySide6 ships every Qt module, and PyInstaller's QtGui hook collects whole plugin *groups*
# (platforms, imageformats, platforminputcontexts) along with whatever those plugins import. The
# result was four copies of a Qt runtime that contained the QML/Quick engine, the 19.7 MB software
# OpenGL fallback, the PDF backend, the TLS stack and the virtual-keyboard input method - none of
# which any of the four applications import (they use QtCore/QtGui/QtWidgets only).
#
# Every pattern below was checked against the collected binaries' PE import tables before it was
# added: the file is reachable only from a plugin the application never loads. That check is what
# makes this a removal rather than a guess - see _bootstrap/plan_qt_prune.py in the local harness.
# The groups and the measured saving per app on PySide6 6.11.1 / Qt 6.11.1:
#
#   opengl32sw.dll          19.68 MB  software rasteriser fallback (QtGui's extra binaries)
#   Qt6Qml*/Qt6Quick*       12.60 MB  QML engine, reached only through the virtual-keyboard plugin
#   Qt6VirtualKeyboard      0.45 MB   the plugin is only loaded when QT_IM_MODULE asks for it
#   Qt6OpenGL               1.89 MB   imported by Qt6Quick only
#   Qt6Network/Qt6Pdf       6.09 MB   reached only through the TLS, PDF and network plugins
#   Qt translations         6.25 MB   every catalogue except the Chinese and English ones
#   qdirect2d/qminimal      1.10 MB   extra platform plugins beside the required qwindows.dll
#
# What is NOT on the list, and why: Qt6Network.dll / QtNetwork.pyd are imported by
# qtuiotouchplugin.dll, Qt6Pdf.dll by the qpdf image-format plugin, Qt6Svg.dll by qsvgicon.dll. Those
# plugins are loaded by name at runtime and keeping them (a few hundred KB) is cheap next to
# removing a DLL that a shipped plugin links against - _bootstrap/verify_prune_safety.py reads the
# import tables of every surviving binary and refused an earlier, more aggressive list for exactly
# those three cases.
#
# The removal is verified outside the build by _bootstrap/verify_prune_safety.py, which re-reads
# every surviving binary's import table with pefile and fails if the prune left an import
# unresolved (compared against the pristine payload, so Windows system libraries are not false
# positives). That check is what makes this list trustworthy. Nothing in this script tries to be
# its own safety net: an earlier attempt to parse PE imports in PowerShell returned silent
# garbage, and a check that always says "fine" is worse than no check at all.
#
# Deliberately NOT pruned: qwindows.dll (the only real platform plugin), the styles plugin, the
# image-format plugins for formats the UI can display or paste, shiboken6, onnxruntime, numpy,
# PIL, tokenizers, fastembed, sqlite-vec, the EROFS runtime and the licences.
#
# Paths are matched as path globs, not fnmatch: fnmatch's `*` also matches "/", so a pattern like
# `_internal/*.dll` silently matches every DLL in the tree and turns the prune into a no-op.
$PrunePatterns = @(
    '**/opengl32sw.dll',
    '**/Qt6Qml*.dll',
    '**/Qt6Quick*.dll',
    '**/Qt6VirtualKeyboard.dll',
    '**/Qt6OpenGL*.dll',
    '**/Qt6ShaderTools.dll',
    '**/plugins/qmltooling/*',
    '**/plugins/platforminputcontexts/*',
    '**/plugins/platforms/qdirect2d.dll',
    '**/plugins/platforms/qminimal.dll',
    '**/translations/*.qm'
)
# The UI is Chinese and Qt renders its own standard dialog buttons from these catalogues, so they
# stay even though they are inside the translations directory the pattern above matches.
$PruneKeepNames = @('qtbase_zh_CN.qm', 'qt_zh_CN.qm', 'qtbase_en.qm', 'qt_en.qm')

function ConvertTo-PathRegex {
    param([string]$Pattern)
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('^')
    $index = 0
    while ($index -lt $Pattern.Length) {
        if ($Pattern[$index] -eq '*' -and ($index + 1) -lt $Pattern.Length -and $Pattern[$index + 1] -eq '*') {
            # `**/` also stands for zero directories: `**/x` must match `x` as well as `a/b/x`.
            if (($index + 2) -lt $Pattern.Length -and $Pattern[$index + 2] -eq '/') {
                [void]$builder.Append('(?:.*/)?')
                $index += 3
            } else {
                [void]$builder.Append('.*')
                $index += 2
            }
            continue
        }
        $char = $Pattern[$index]
        if ($char -eq '*') { [void]$builder.Append('[^/]*') }
        elseif ($char -eq '?') { [void]$builder.Append('[^/]') }
        else { [void]$builder.Append([regex]::Escape($char)) }
        $index++
    }
    [void]$builder.Append('$')
    return [regex]::new($builder.ToString(), 'IgnoreCase')
}

$pruneRegexes = @($PrunePatterns | ForEach-Object { ConvertTo-PathRegex $_ })

# Walks one app root, deletes the files the patterns match and reports what it did. It returns a
# small result object rather than the file list: an earlier version returned the array while the
# caller read `.files`, so the prune silently reported "0 files, 0 bytes" and deleted nothing.
function Remove-UnusedPayloadFiles {
    param([string]$AppPath, [string[]]$Exclude = @())
    $matched = @()
    foreach ($file in (Get-ChildItem $AppPath -Recurse -File)) {
        $rel = $file.FullName.Substring($AppPath.Length + 1).Replace('\', '/')
        # The main app root must not walk into the sub-tools or the licences: those are pruned as
        # their own app roots, and claiming their files here would double-count them.
        $excluded = $false
        foreach ($glob in $Exclude) {
            if ($rel -like $glob) { $excluded = $true; break }
        }
        if ($excluded) { continue }
        # Never touch the shipped preset: it is staged separately for -BundleModel, and the slim
        # build relies on it being absent.
        if ($rel -like 'models/*') { continue }
        if ($PruneKeepNames -contains $file.Name) { continue }
        foreach ($regex in $pruneRegexes) {
            if ($regex.IsMatch($rel)) { $matched += $file; break }
        }
    }

    $bytes = 0L
    foreach ($file in $matched) {
        $bytes += $file.Length
        Remove-Item -LiteralPath $file.FullName -Force
    }
    return [pscustomobject]@{ files = @($matched).Count; bytes = $bytes }
}

# Sub-tools live under tools/<name>/ exactly where effect_tools.main looks for them.
New-Item -ItemType Directory -Force -Path (Join-Path $appDir 'tools\erofs_parser'), (Join-Path $appDir 'tools\reminder'), (Join-Path $appDir 'tools\knowledge_base') | Out-Null
$assembleWatch = [Diagnostics.Stopwatch]::StartNew()
foreach ($pair in @(
    @{ from = (Join-Path $stage 'erofs\erofs-parser\*'); to = (Join-Path $appDir 'tools\erofs_parser') },
    @{ from = (Join-Path $stage 'reminder\reminder-tool\*'); to = (Join-Path $appDir 'tools\reminder') },
    @{ from = (Join-Path $stage 'knowledge\knowledge-base\*'); to = (Join-Path $appDir 'tools\knowledge_base') }
)) {
    if (Test-Path $pair.from) { Copy-Item $pair.from $pair.to -Recurse -Force }
}
# A plain re-run never rebuilds the tools, so the stage directories above may be stale or gone: the
# EROFS runtime and the licence texts are therefore copied from the checkout, not from the stage.
$erofsBin = Join-Path $root 'tools\erofs_parser\bin'
if (Test-Path $erofsBin) {
    Copy-Item $erofsBin (Join-Path $appDir 'tools\erofs_parser\bin') -Recurse -Force
} else {
    Write-Output "    WARNING: $erofsBin is missing - the EROFS runtime will not be packaged."
}
foreach ($file in 'LICENSE', 'THIRD_PARTY_NOTICES.md') {
    Copy-Item (Join-Path $root $file) $appDir -Force
}
Copy-Item (Join-Path $root 'licenses') $appDir -Recurse -Force
$assembleWatch.Stop()
$script:Stages.Add(@{ stage = 'assemble'; seconds = [math]::Round($assembleWatch.Elapsed.TotalSeconds, 1); skipped = $false })
Write-Output "=== assembled: $appDir ==="
Get-ChildItem $appDir | Select-Object Mode, Name | Format-Table -AutoSize | Out-String
$payloadBytes = (Get-ChildItem $appDir -Recurse -File | Measure-Object Length -Sum).Sum

Write-Output ("    payload {0:N1} MB, exe count {1}" -f ($payloadBytes / 1MB), (Get-ChildItem $appDir -Recurse -File -Filter *.exe).Count)

# $payloadBytes was measured right after assembly, so the bytes freed can be reported honestly.
$beforeBytes = $payloadBytes
$pruneWatch = [Diagnostics.Stopwatch]::StartNew()
$pruneTotals = @{ files = 0; bytes = 0L }
$result = Remove-UnusedPayloadFiles -AppPath $appDir -Exclude @('tools/*', 'licenses/*')
$pruneTotals.files += $result.files
$pruneTotals.bytes += $result.bytes
foreach ($subTool in 'tools\erofs_parser', 'tools\reminder', 'tools\knowledge_base') {
    $subPath = Join-Path $appDir $subTool
    if (-not (Test-Path $subPath)) { continue }
    $result = Remove-UnusedPayloadFiles -AppPath $subPath
    $pruneTotals.files += $result.files
    $pruneTotals.bytes += $result.bytes
}
$pruneWatch.Stop()
$afterBytes = (Get-ChildItem $appDir -Recurse -File | Measure-Object Length -Sum).Sum
Write-Output ("=== pruned {0} unused Qt/runtime file(s): {1:N1} MB -> {2:N1} MB (saved {3:N1} MB) in {4:N1}s ===" -f `
    $pruneTotals.files, ($beforeBytes / 1MB), ($afterBytes / 1MB), (($beforeBytes - $afterBytes) / 1MB), $pruneWatch.Elapsed.TotalSeconds)
$script:Stages.Add(@{
    stage = 'prune'
    seconds = [math]::Round($pruneWatch.Elapsed.TotalSeconds, 1)
    skipped = $false
    files_removed = $pruneTotals.files
    mb_removed = [math]::Round($pruneTotals.bytes / 1MB, 1)
})


# Verification: launch through WMI so the process is not a child of this shell, then look for a
# real application window. Skipped with -SkipVerify, which is what iteration and CI use.
function Test-WmiLaunch {
    param([string]$Exe, [string]$ProcName, [string]$Label, [string[]]$ExtraArgs = @())
    # Fail safe: a CI runner may have no CIM/WMI at all. Verification is a convenience, so a
    # missing provider is reported and the build carries on rather than failing a good build.
    if (-not (Get-Command Invoke-CimMethod -ErrorAction SilentlyContinue)) {
        Write-Output ("{0,-16} skipped: Invoke-CimMethod is not available" -f $Label)
        return
    }
    Get-Process -Name $ProcName -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    $args = "`"$Exe`""
    foreach ($extra in $ExtraArgs) { $args += " `"$extra`"" }
    $r = $null
    try { $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $args } }
    catch { Write-Output ("{0,-16} skipped: {1}" -f $Label, $_.Exception.Message); return }
    $title = ''
    for ($i = 0; $i -lt 25; $i++) {
        Start-Sleep -Seconds 1
        $t = (Get-Process -Name $ProcName -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle } | Select-Object -First 1).MainWindowTitle
        if ($t) { $title = $t; break }
    }
    Write-Output ("{0,-16} WMI pid={1,-7} window='{2}' after {3}s" -f $Label, $r.ProcessId, $title, $i)
    if (Get-Command taskkill -ErrorAction SilentlyContinue) { taskkill /IM "$ProcName.exe" /T /F 2>&1 | Out-Null }
    # Cleanup must be verified, not assumed: taskkill can fail with "Access is denied"
    # (observed in this project) and the old code piped that away, so a run could report
    # success while the window it launched was still alive.
    $killCode = $LASTEXITCODE
    $gone = $false
for ($k = 0; $k -lt 20; $k++) {
        Start-Sleep -Milliseconds 250
        if (-not (Get-Process -Name $ProcName -ErrorAction SilentlyContinue)) { $gone = $true; break }
    }
if (-not $gone) {
        Write-Output ("{0,-16} LEFT RUNNING after taskkill (exit {1}) - this window was not cleaned up" -f $Label, $killCode)
        $script:LeftRunning = [int]$script:LeftRunning + 1
    }
}

if ($SkipVerify) {
    Write-Output "=== verification skipped (-SkipVerify) ==="
    $script:Stages.Add(@{ stage = 'verify'; seconds = 0; skipped = $true; reason = 'not-requested' })
} else {
    Write-Output "=== verification (WMI launch, real user environment) ==="
    $verifyWatch = [Diagnostics.Stopwatch]::StartNew()
    Test-WmiLaunch -Exe (Join-Path $appDir 'effect-tools.exe') -ProcName 'effect-tools' -Label 'main app'
    Test-WmiLaunch -Exe (Join-Path $appDir 'tools\erofs_parser\erofs-parser.exe') -ProcName 'erofs-parser' -Label 'erofs-parser'
    Test-WmiLaunch -Exe (Join-Path $appDir 'tools\reminder\reminder-tool.exe') -ProcName 'reminder-tool' -Label 'reminder-tool'
    # Point the knowledge base at a workspace database: this session cannot write to
    # %LOCALAPPDATA%, which is where it would otherwise create its database.
    Test-WmiLaunch -Exe (Join-Path $appDir 'tools\knowledge_base\knowledge-base.exe') -ProcName 'knowledge-base' -Label 'knowledge-base' `
        -ExtraArgs @('--db', (Join-Path $root 'release\smoke-knowledge.db'))
    $verifyWatch.Stop()
    $script:Stages.Add(@{ stage = 'verify'; seconds = [math]::Round($verifyWatch.Elapsed.TotalSeconds, 1); skipped = $false })
}

$totalWatch.Stop()
$summary = [ordered]@{
    finished_at = (Get-Date).ToString('s')
    total_seconds = [math]::Round($totalWatch.Elapsed.TotalSeconds, 1)
    only = ($OnlyList -join ',')
    clean = $DoClean
    verify = (-not $SkipVerify)
    extra_tools = $ExtraTools
    python = (@($pythonExe) + $pythonLead) -join ' '
    payload_mb = [math]::Round($payloadBytes / 1MB, 1)
    stages = $script:Stages
}
$summary | ConvertTo-Json -Depth 5 | Set-Content -Path $timingFile -Encoding UTF8
Write-Output ""
Write-Output ("=== verification clean-up: {0} window(s) could not be closed ===" -f ([int]$script:LeftRunning))
Write-Output ("=== timings (total {0:N1}s) ===" -f $totalWatch.Elapsed.TotalSeconds)
foreach ($stage in $script:Stages) {
    $mark = if ($stage.skipped) { 'skipped' } else { "{0,7:N1}s" -f $stage.seconds }
    Write-Output ("    {0,-16} {1}" -f $stage.stage, $mark)
}
Write-Output "    (recorded in build\last-build.json)"
