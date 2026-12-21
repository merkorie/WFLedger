# Reads the text on screen using Windows' built-in OCR (no download, nothing leaves this PC).
# Usage: powershell -File ocr.ps1            -> captures the Warframe window (or the main screen) and prints JSON lines
#        powershell -File ocr.ps1 -Image x.png  -> reads an existing image instead (used for testing)
param([string]$Image = "", [switch]$Serve)
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Runtime.WindowsRuntime, System.Drawing, System.Windows.Forms
Add-Type @"
using System; using System.Runtime.InteropServices;
public class W { [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out R r);
  [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [StructLayout(LayoutKind.Sequential)] public struct R { public int L, T, Rt, B; } }
"@
[void][W]::SetProcessDPIAware()
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq "AsTask" -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq "IAsyncOperation``1" })[0]
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result }

function Invoke-Ocr([string]$Img, [string]$Band = "") {
  $tmp = $Img; $x0 = 0; $y0 = 0; $front = $true; $bmp = $null
  if ($Img -and $Band) { $bmp = [System.Drawing.Bitmap]::FromFile($Img) }
  if (-not $Img) {
    $r = New-Object W+R; $found = $false
    $p = Get-Process -Name "Warframe.x64", "Warframe" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
    if ($p -and -not [W]::IsIconic($p.MainWindowHandle) -and [W]::GetWindowRect($p.MainWindowHandle, [ref]$r)) { $found = $true }
    if (-not $found -or ($r.Rt - $r.L) -lt 300) { $b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; $r.L = $b.X; $r.T = $b.Y; $r.Rt = $b.X + $b.Width; $r.B = $b.Y + $b.Height }
    $front = [bool]($found -and [W]::GetForegroundWindow() -eq $p.MainWindowHandle)
    $w = $r.Rt - $r.L; $h = $r.B - $r.T; $x0 = $r.L; $y0 = $r.T
    $bmp = New-Object System.Drawing.Bitmap $w, $h
    $g = [System.Drawing.Graphics]::FromImage($bmp); $g.CopyFromScreen($r.L, $r.T, 0, 0, $bmp.Size); $g.Dispose()
    $tmp = Join-Path $env:TEMP "wfl-ocr.bmp"
    if (-not $Band) { $bmp.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Bmp); $bmp.Dispose(); $bmp = $null }   # BMP: PNG encoding a 1440p frame costs ~0.3s
  }
  $bandY = 0; $bandX = 0; $scale = 1
  if ($Band -and $bmp) {            # zoomed strip: name text that sits over artwork often reads at 2x when it doesn't at 1x
    $p = $Band.Split(","); $by0 = [Math]::Max(0, [int]$p[0]); $by1 = [Math]::Min($bmp.Height, [int]$p[1]); $scale = [int]$p[2]; $bandY = $by0
    $bx0 = 0; $bx1 = $bmp.Width; if ($p.Count -ge 5) { $bx0 = [Math]::Max(0, [int]$p[3]); $bx1 = [Math]::Min($bmp.Width, [int]$p[4]) }; $bandX = $bx0
    $crop = New-Object System.Drawing.Bitmap (($bx1 - $bx0) * $scale), (($by1 - $by0) * $scale)
    $g = [System.Drawing.Graphics]::FromImage($crop); $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.DrawImage($bmp, (New-Object System.Drawing.Rectangle 0, 0, $crop.Width, $crop.Height), (New-Object System.Drawing.Rectangle $bx0, $by0, ($bx1 - $bx0), ($by1 - $by0)), [System.Drawing.GraphicsUnit]::Pixel); $g.Dispose()
    $tmp = Join-Path $env:TEMP "wfl-ocr-band.bmp"; $crop.Save($tmp, [System.Drawing.Imaging.ImageFormat]::Bmp); $crop.Dispose(); $bmp.Dispose()
  }
  $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($tmp)) ([Windows.Storage.StorageFile])
  $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $sb = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $stream.Dispose()                  # release the file so the next capture can overwrite it
  $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  $res = Await ($eng.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
  $out = @()
  foreach ($l in $res.Lines) {
    $ws = @($l.Words | ForEach-Object { $_.BoundingRect })
    $minx = ($ws | ForEach-Object { $_.X } | Measure-Object -Minimum).Minimum; $miny = ($ws | ForEach-Object { $_.Y } | Measure-Object -Minimum).Minimum
    $maxx = ($ws | ForEach-Object { $_.X + $_.Width } | Measure-Object -Maximum).Maximum; $maxy = ($ws | ForEach-Object { $_.Y + $_.Height } | Measure-Object -Maximum).Maximum
    $out += [pscustomobject]@{ text = $l.Text; x = [int]($minx / $scale + $bandX); y = [int]($miny / $scale + $bandY); w = [int](($maxx - $minx) / $scale); h = [int](($maxy - $miny) / $scale) }
  }
  return ([pscustomobject]@{ width = [int]($sb.PixelWidth / $scale); height = [int]($sb.PixelHeight / $scale + $bandY); origin_x = $x0; origin_y = $y0; front = $front; lines = $out } | ConvertTo-Json -Depth 4 -Compress)
}
if ($Serve) {                       # stay running: one line in (a file path, or blank for the Warframe window), one JSON line out
  while ($true) {
    $line = [Console]::In.ReadLine(); if ($null -eq $line) { break }
    try { $parts = $line.Trim().Split("|"); $o = Invoke-Ocr $parts[0] ($(if ($parts.Count -gt 1) { $parts[1] } else { "" })) } catch { $o = (@{ error = "$_"; lines = @() } | ConvertTo-Json -Compress) }
    [Console]::Out.WriteLine($o); [Console]::Out.Flush()
  }
} else { Invoke-Ocr $Image }
