# 生成 SKILL 管理器的图标（256×256 PNG，蓝色圆角底 + 白色技能卡 + 橙色版本角标）。
# 只在需要重新生成图标时手动运行：.\scripts\make_skill_icon.ps1
Add-Type -AssemblyName System.Drawing

function New-RoundedPath([float]$x, [float]$y, [float]$w, [float]$h, [float]$r) {
    $path = [System.Drawing.Drawing2D.GraphicsPath]::new()
    $d = $r * 2
    $path.AddArc($x, $y, $d, $d, 180, 90)
    $path.AddArc($x + $w - $d, $y, $d, $d, 270, 90)
    $path.AddArc($x + $w - $d, $y + $h - $d, $d, $d, 0, 90)
    $path.AddArc($x, $y + $h - $d, $d, $d, 90, 90)
    $path.CloseFigure()
    return $path
}

$bitmap = [System.Drawing.Bitmap]::new(256, 256, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$graphics.Clear([System.Drawing.Color]::Transparent)

$blue = [System.Drawing.ColorTranslator]::FromHtml("#2f80ed")
$orange = [System.Drawing.ColorTranslator]::FromHtml("#f59e0b")
$white = [System.Drawing.Color]::White

$graphics.FillPath([System.Drawing.SolidBrush]::new($blue), (New-RoundedPath 8 8 240 240 52))
$graphics.FillPath([System.Drawing.SolidBrush]::new($white), (New-RoundedPath 60 54 136 148 18))
$graphics.FillRectangle([System.Drawing.SolidBrush]::new($blue), 82, 88, 92, 12)
$graphics.FillRectangle([System.Drawing.SolidBrush]::new($blue), 82, 112, 70, 12)
$graphics.FillRectangle([System.Drawing.SolidBrush]::new($blue), 82, 136, 84, 12)
$graphics.FillPath([System.Drawing.SolidBrush]::new($orange), (New-RoundedPath 148 158 58 58 14))
$graphics.FillRectangle([System.Drawing.SolidBrush]::new($white), 168, 176, 18, 6)
$graphics.FillRectangle([System.Drawing.SolidBrush]::new($white), 174, 170, 6, 18)
$graphics.Dispose()

$target = Join-Path (Split-Path -Parent $PSScriptRoot) "icons\skill-manager.png"
$bitmap.Save($target, [System.Drawing.Imaging.ImageFormat]::Png)
$bitmap.Dispose()
Write-Output "已生成 $target"
