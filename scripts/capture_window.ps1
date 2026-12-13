param(
    [string]$ProcessName = "effect-tools",
    [string]$OutFile = "shots\window.png",
    [string]$TitleLike = ""
)

# 抓取某个进程的主窗口。
#
# 注意：本机是 200% 缩放，而 PowerShell 默认是 DPI 无关进程，GetWindowRect 拿到的是
# 虚拟化坐标（DPI 单位）。直接用它会截出窗口左上角的四分之一。这里先把当前线程切到
# Per-Monitor DPI 感知，再按物理像素截图。

Add-Type -AssemblyName System.Drawing

$sig = @"
using System;
using System.Text;
using System.Runtime.InteropServices;
public class Win32Shot {
    [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hwnd, out RECT rect);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hwnd, int cmd);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern int GetWindowTextLength(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr hwnd, StringBuilder text, int max);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc callback, IntPtr extra);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    public delegate bool EnumWindowsProc(IntPtr hwnd, IntPtr extra);
    public struct RECT { public int Left, Top, Right, Bottom; }
}
"@
if (-not ("Win32Shot" -as [type])) { Add-Type $sig }

# -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
[void][Win32Shot]::SetThreadDpiAwarenessContext([IntPtr]::new(-4))

function Get-WindowTitle([IntPtr]$hwnd) {
    $length = [Win32Shot]::GetWindowTextLength($hwnd)
    if ($length -le 0) { return "" }
    $builder = New-Object System.Text.StringBuilder ($length + 1)
    [void][Win32Shot]::GetWindowText($hwnd, $builder, $builder.Capacity)
    return $builder.ToString()
}

$process = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $process) { Write-Output "NO_PROCESS"; exit 1 }

$script:target = [IntPtr]::Zero
$script:title = ""
$callback = {
    param([IntPtr]$hwnd, [IntPtr]$extra)
    $pidValue = 0
    [void][Win32Shot]::GetWindowThreadProcessId($hwnd, [ref]$pidValue)
    if ($pidValue -ne $process.Id) { return $true }
    if (-not [Win32Shot]::IsWindowVisible($hwnd)) { return $true }
    $text = Get-WindowTitle $hwnd
    if ([string]::IsNullOrWhiteSpace($text)) { return $true }
    if ($TitleLike -and ($text -notlike "*$TitleLike*")) { return $true }
    $script:target = $hwnd
    $script:title = $text
    return $false
}
[void][Win32Shot]::EnumWindows($callback, [IntPtr]::Zero)

if ($script:target -eq [IntPtr]::Zero) {
    Write-Output "NO_WINDOW title=$($process.MainWindowTitle)"
    exit 2
}

[void][Win32Shot]::ShowWindow($script:target, 9)
Start-Sleep -Milliseconds 300

$rect = New-Object Win32Shot+RECT
[void][Win32Shot]::GetWindowRect($script:target, [ref]$rect)
$width = $rect.Right - $rect.Left
$height = $rect.Bottom - $rect.Top
if ($width -le 0 -or $height -le 0) { Write-Output "BAD_RECT"; exit 3 }

$bitmap = New-Object System.Drawing.Bitmap $width, $height
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$hdc = $graphics.GetHdc()
$ok = [Win32Shot]::PrintWindow($script:target, $hdc, 2)
$graphics.ReleaseHdc($hdc)
$graphics.Dispose()
$directory = Split-Path -Parent $OutFile
if ($directory -and -not (Test-Path $directory)) { New-Item -ItemType Directory -Force -Path $directory | Out-Null }
$bitmap.Save((Join-Path (Get-Location) $OutFile), [System.Drawing.Imaging.ImageFormat]::Png)
$bitmap.Dispose()
Write-Output "OK title=$($script:title) size=$($width)x$($height) printWindow=$ok file=$OutFile"
