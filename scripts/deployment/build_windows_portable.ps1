#Requires -Version 5.1
<#
.SYNOPSIS
    Build a self-contained portable Windows x64 bundle of boris-next.
.DESCRIPTION
    Assembles a standalone Python 3.15.3 + PySide6 6.12 LTS (QtMultimedia FFmpeg 9.0.2)
    + imageio-ffmpeg portable directory with a native BORIS.exe Win64 GUI launcher,
    verifies the assembled bundle with an empty PATH, and packages it as a .zip archive.
#>
[CmdletBinding()]
param(
    [string]$OutDir = "",
    [string]$PythonVersion = "3.15.3",
    [switch]$CoreOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if (-not $OutDir) {
    $OutDir = Join-Path $RepoRoot "dist"
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$OutDir = (Resolve-Path $OutDir).Path

$WorkRoot = Join-Path $env:TEMP ("boris-win-build-" + [System.Guid]::NewGuid().ToString("N").Substring(0, 8))
$UvDir = Join-Path $WorkRoot "uv-bin"
$PyInstallDir = Join-Path $WorkRoot "uv-python"
$WheelDir = Join-Path $WorkRoot "wheels"
$StageRoot = Join-Path $WorkRoot "stage"
New-Item -ItemType Directory -Force -Path $UvDir, $PyInstallDir, $WheelDir, $StageRoot | Out-Null

function Get-UvExe {
    $existing = Get-Command uv -ErrorAction SilentlyContinue
    if ($existing) { return $existing.Source }
    foreach ($cand in @("$env:USERPROFILE\.local\bin\uv.exe", "$env:USERPROFILE\.cargo\bin\uv.exe")) {
        if (Test-Path $cand) { return $cand }
    }
    $uvZip = Join-Path $WorkRoot "uv.zip"
    Write-Host "[1/7] Downloading portable uv..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip" -OutFile $uvZip
    & tar.exe -xf $uvZip -C $UvDir
    if ($LASTEXITCODE -ne 0) { throw "tar.exe failed extracting uv.zip ($LASTEXITCODE)" }
    $uvExe = Get-ChildItem -Path $UvDir -Recurse -Filter "uv.exe" | Select-Object -First 1
    if (-not $uvExe) { throw "Failed to extract uv.exe" }
    return $uvExe.FullName
}

try {
    $UvExe = Get-UvExe
    Write-Host "Using uv: $UvExe"

    # Extract runtime version from boris/version.py
    $verMatch = Select-String -Path (Join-Path $RepoRoot "boris\version.py") -Pattern '__version__\s*=\s*"([^"]+)"'
    $BorisVersion = if ($verMatch) { $verMatch.Matches[0].Groups[1].Value } else { "10.0.5" }
    $BundleName = "BORIS-next-$BorisVersion-win64"
    $BundleDir = Join-Path $StageRoot $BundleName
    $TargetPyDir = Join-Path $BundleDir "python"
    New-Item -ItemType Directory -Force -Path $BundleDir | Out-Null

    Write-Host "[2/7] Installing standalone CPython $PythonVersion (x86_64-pc-windows-msvc)..."
    $env:UV_PYTHON_INSTALL_DIR = $PyInstallDir
    & $UvExe python install $PythonVersion --no-bin
    if ($LASTEXITCODE -ne 0) { throw "uv python install $PythonVersion failed ($LASTEXITCODE)" }

    $InstalledPy = Get-ChildItem -Path $PyInstallDir -Directory -Filter "cpython-$PythonVersion-*" | Select-Object -First 1
    if (-not $InstalledPy) { throw "Installed CPython $PythonVersion directory not found under $PyInstallDir" }
    Copy-Item -Path $InstalledPy.FullName -Destination $TargetPyDir -Recurse -Force
    Get-ChildItem -Path $TargetPyDir -Recurse -Filter "EXTERNALLY-MANAGED" -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    $PyExe = Join-Path $TargetPyDir "python.exe"
    if (-not (Test-Path $PyExe)) { throw "python.exe missing in $TargetPyDir" }

    Write-Host "[3/7] Building boris-next wheel and installing into portable Python..."
    Push-Location $RepoRoot
    try {
        & $UvExe build --wheel --out-dir $WheelDir
        if ($LASTEXITCODE -ne 0) { throw "uv build --wheel failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
    $WheelFile = Get-ChildItem -Path $WheelDir -Filter "*.whl" | Select-Object -First 1
    if (-not $WheelFile) { throw "Wheel not found in $WheelDir" }

    $InstallSpec = if ($CoreOnly) { $WheelFile.FullName } else { "$($WheelFile.FullName)[analysis]" }
    & $UvExe pip install --python $PyExe --break-system-packages --no-cache $InstallSpec
    if ($LASTEXITCODE -ne 0) { throw "uv pip install failed ($LASTEXITCODE)" }

    Write-Host "[4/7] Pruning unused stdlib and Qt bloat (keeping QtMultimedia + FFmpeg + SVG)..."
    $PrunePaths = @(
        "tcl", "include", "share", "Tools",
        "Lib\ensurepip", "Lib\pydoc_data", "Lib\tkinter", "Lib\turtledemo", "Lib\venv", "Lib\test", "Lib\idlelib",
        "Lib\site-packages\PySide6\glue",
        "Lib\site-packages\PySide6\qml",
        "Lib\site-packages\PySide6\translations",
        "Lib\site-packages\PySide6\examples",
        "Lib\site-packages\PySide6\typesystems",
        "Lib\site-packages\PySide6\include",
        "Lib\site-packages\PySide6\plugins\geoservices",
        "Lib\site-packages\PySide6\plugins\qmltooling",
        "Lib\site-packages\PySide6\plugins\sensors",
        "Lib\site-packages\PySide6\plugins\sqldrivers",
        "Lib\site-packages\PySide6\plugins\texttospeech",
        "Lib\site-packages\PySide6\plugins\position",
        "Lib\site-packages\PySide6\plugins\webview",
        "Lib\site-packages\PySide6\plugins\canbus",
        "Lib\site-packages\PySide6\plugins\scxmldatamodel",
        "Lib\site-packages\PySide6\plugins\virtualkeyboard"
    )
    foreach ($rel in $PrunePaths) {
        $p = Join-Path $TargetPyDir $rel
        if (Test-Path $p) { Remove-Item -Path $p -Recurse -Force -ErrorAction SilentlyContinue }
    }

    $PySideDir = Join-Path $TargetPyDir "Lib\site-packages\PySide6"
    $PruneGlobs = @(
        "assistant.exe", "designer.exe", "linguist.exe", "lrelease.exe", "lupdate.exe",
        "qmllint.exe", "qmlformat.exe", "qmlls.exe", "qmltyperegistrar.exe", "rcc.exe", "uic.exe",
        "Qt6WebEngine*", "Qt6Quick*", "Qt6Qml*", "Qt6Pdf*", "Qt6Designer*", "Qt6Sql*",
        "Qt6Sensors*", "Qt6TextToSpeech*", "Qt6Positioning*", "Qt6Location*", "Qt63D*",
        "Qt6Charts*", "Qt6DataVisualization*", "Qt6Graphs*", "Qt6Bluetooth*", "Qt6Nfc*",
        "Qt6RemoteObjects*", "Qt6Scxml*", "Qt6SerialBus*", "Qt6SerialPort*", "Qt6VirtualKeyboard*",
        "Qt6WebChannel*", "Qt6WebSockets*", "Qt6SpatialAudio*", "Qt6HttpServer*", "Qt6Grpc*",
        "Qt6Protobuf*", "Qt6StateMachine*", "Qt6Test*", "Qt6Help*", "Qt6UiTools*",
        "QtWebEngine*", "QtQuick*", "QtQml*", "QtPdf*", "QtDesigner*", "QtSql*",
        "QtSensors*", "QtTextToSpeech*", "QtPositioning*", "QtLocation*", "Qt3D*",
        "QtCharts*", "QtDataVisualization*", "QtGraphs*", "QtBluetooth*", "QtNfc*",
        "QtRemoteObjects*", "QtScxml*", "QtSerialBus*", "QtSerialPort*", "QtWebChannel*",
        "QtWebSockets*", "QtSpatialAudio*", "QtHttpServer*", "QtTest*", "QtHelp*",
        "QtWebEngineProcess.exe"
    )
    foreach ($glob in $PruneGlobs) {
        Get-ChildItem -Path $PySideDir -Filter $glob -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    }
    # Strip __pycache__ to keep archive crisp & deterministic
    Get-ChildItem -Path $TargetPyDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host "[5/7] Generating BORIS-next.ico, native Win64 BORIS-next.exe launcher, and licenses..."
    $IcoPath = Join-Path $WorkRoot "boris.ico"
    $PngPath = Join-Path $RepoRoot "boris\icons\logo_eye.128px.png"
    & $PyExe -c "from PIL import Image; img = Image.open(r'$PngPath').convert('RGBA'); img.save(r'$IcoPath', format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64),(128,128)])"
    if ($LASTEXITCODE -ne 0) { throw "Failed to generate boris.ico" }

    $Csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    $LauncherCs = Join-Path $WorkRoot "BorisLauncher.cs"
    $LauncherExe = Join-Path $BundleDir "BORIS-next.exe"
    @"
using System;
using System.Diagnostics;
using System.IO;
using System.Text;

class BorisLauncher {
    static string QuoteArg(string arg) {
        if (string.IsNullOrEmpty(arg)) return "\"\"";
        if (arg.IndexOfAny(new[] { ' ', '\t', '\n', '\v', '"' }) < 0) return arg;
        var sb = new StringBuilder("\"");
        int bs = 0;
        foreach (char c in arg) {
            if (c == '\\') { bs++; }
            else if (c == '"') { sb.Append('\\', bs * 2 + 1).Append('"'); bs = 0; }
            else { if (bs > 0) { sb.Append('\\', bs); bs = 0; } sb.Append(c); }
        }
        if (bs > 0) sb.Append('\\', bs * 2);
        return sb.Append('"').ToString();
    }

    [STAThread]
    static int Main(string[] args) {
        string baseDir = AppDomain.CurrentDomain.BaseDirectory;
        string pyw = Path.Combine(baseDir, "python", "pythonw.exe");
        if (!File.Exists(pyw)) pyw = Path.Combine(baseDir, "python", "python.exe");
        var sb = new StringBuilder("-m boris");
        foreach (string a in args) sb.Append(' ').Append(QuoteArg(a));
        var psi = new ProcessStartInfo {
            FileName = pyw,
            Arguments = sb.ToString(),
            UseShellExecute = false
        };
        psi.EnvironmentVariables["PYTHONUTF8"] = "1";
        using (var proc = Process.Start(psi)) {
            if (proc == null) return 1;
            return 0;
        }
    }
}
"@ | Set-Content -Path $LauncherCs -Encoding UTF8

    if (Test-Path $Csc) {
        & $Csc /nologo /optimize+ /platform:x64 /target:winexe "/win32icon:$IcoPath" "/out:$LauncherExe" $LauncherCs
        if ($LASTEXITCODE -ne 0) { throw "csc.exe failed ($LASTEXITCODE)" }
    } else {
        Write-Warning "csc.exe not found; skipping BORIS.exe native stub"
    }

    @"
@echo off
setlocal
set "PYTHONUTF8=1"
"%~dp0python\python.exe" -m boris %*
"@ | Set-Content -Path (Join-Path $BundleDir "BORIS-next-console.bat") -Encoding ASCII

    @"
@echo off
setlocal
set "PYTHONUTF8=1"
"%~dp0python\python.exe" -m boris.boris_cli %*
"@ | Set-Content -Path (Join-Path $BundleDir "boris-next-cli.bat") -Encoding ASCII

    Copy-Item -Path (Join-Path $RepoRoot "LICENSE.TXT") -Destination (Join-Path $BundleDir "LICENSE.TXT") -Force
    Copy-Item -Path (Join-Path $RepoRoot "THIRD_PARTY_NOTICES.md") -Destination (Join-Path $BundleDir "THIRD_PARTY_NOTICES.md") -Force
    Copy-Item -Path (Join-Path $RepoRoot "boris\icons\lucide\LICENSE") -Destination (Join-Path $BundleDir "LUCIDE-LICENSE.TXT") -Force
    Copy-Item -Path (Join-Path $RepoRoot "boris\fonts\LICENSE") -Destination (Join-Path $BundleDir "FIRA-OFL-LICENSE.TXT") -Force

    Write-Host "[6/7] Running self-contained verification inside portable bundle (PATH='')..."
    $VerifyPy = Join-Path $WorkRoot "verify_portable.py"
    @'
import os, subprocess, sys, tempfile, time
from pathlib import Path

os.environ["PATH"] = ""
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import PySide6
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from boris import audio_stream, qt_media_player, theme, transitions, utilities as util
from boris.version import __version__

print(f"Portable Python {sys.version.split()[0]} | PySide6 {PySide6.__version__} | BORIS {__version__}")

# 1) Memory info (GlobalMemoryStatusEx, zero wmic)
err, mem = util.get_memory()
assert not err and mem["total_memory"] > 0, (err, mem)
print("get_memory OK:", mem)

# 2) Bundled imageio-ffmpeg with PATH=""
ok_ff, ff_bin = util.check_ffmpeg_path()
assert ok_ff and Path(ff_bin).is_file(), (ok_ff, ff_bin)
print("check_ffmpeg_path OK:", ff_bin)

# 3) QtMultimedia video decode + screenshot + audio peaks + transition PNG with PATH=""
app = QApplication([])
def spin_until(pred, timeout_s=8.0):
    dl = time.perf_counter() + timeout_s
    loop = QEventLoop()
    while time.perf_counter() < dl:
        if pred():
            return True
        QTimer.singleShot(20, loop.quit)
        loop.exec()
    return bool(pred())

with tempfile.TemporaryDirectory() as td:
    td_p = Path(td)
    clip = td_p / "win_smoke.mp4"
    subprocess.run([
        ff_bin, "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
        "-c:v", "mpeg4", "-c:a", "aac", str(clip),
    ], check=True)

    canvas = qt_media_player.QtVideoCanvas(id_=0)
    canvas.resize(320, 240)
    adapter = qt_media_player.QtMediaPlayerAdapter(canvas)
    adapter.play(str(clip))
    assert spin_until(lambda: adapter.screenshot_raw() is not None, timeout_s=8.0), "QtMultimedia failed to decode frame"
    shot = adapter.screenshot_raw()
    assert shot is not None and shot.size == (320, 240), shot
    adapter.terminate()
    canvas.close()
    print("QtMultimedia video + screenshot OK:", shot.size)

    done = []
    errs = []
    ldr = audio_stream.AudioPeakLoader()
    ldr.finished.connect(done.append)
    ldr.failed.connect(errs.append)
    ldr.start(str(clip), ff_bin, cache_dir=td_p / "cache")
    assert spin_until(lambda: bool(done) or bool(errs), timeout_s=8.0), "AudioPeakLoader timed out"
    assert not errs and done and done[0].total_samples > 0, (errs, done)
    ldr.cancel()
    print("AudioPeakLoader (imageio-ffmpeg) OK:", done[0].total_samples, "samples")

    diag = td_p / "diag.png"
    ok_diag = transitions.render_transition_diagram_qt(
        'digraph G { "Walk" -> "Rest" [label="0.5"]; "Rest" -> "Walk" [label="1.0"]; }',
        str(diag),
    )
    assert ok_diag and diag.is_file() and diag.stat().st_size > 1000, (ok_diag, diag.is_file())
    print("Pure-Qt transition diagram OK:", diag.stat().st_size, "bytes")

# 4) MainWindow cold boot + Lucide icons
t0 = time.perf_counter()
res = subprocess.run(
    [sys.executable, "-m", "boris", "-q", "-n", "-f"],
    env={**os.environ, "PATH": "", "QT_QPA_PLATFORM": "offscreen"},
    capture_output=True, text=True, timeout=30, check=False,
)
dt_ms = (time.perf_counter() - t0) * 1000.0
assert res.returncode == 0, f"boris --quit failed ({res.returncode}): {res.stderr}"
print(f"BORIS cold boot --quit OK in {dt_ms:.1f} ms")
'@ | Set-Content -Path $VerifyPy -Encoding UTF8

    & $PyExe $VerifyPy
    if ($LASTEXITCODE -ne 0) { throw "Portable verification failed ($LASTEXITCODE)" }

    Write-Host "[7/7] Packaging $BundleName-portable.zip..."
    $ZipName = if ($CoreOnly) { "$BundleName-core-portable.zip" } else { "$BundleName-portable.zip" }
    $ZipPath = Join-Path $OutDir $ZipName
    if (Test-Path $ZipPath) { Remove-Item -Path $ZipPath -Force }

    # Prefer Windows built-in bsdtar (-a -c -f) for much faster zip compression
    Push-Location $StageRoot
    try {
        & tar.exe -a -c -f $ZipPath $BundleName
        if ($LASTEXITCODE -ne 0) {
            Compress-Archive -Path $BundleDir -DestinationPath $ZipPath -Force -CompressionLevel Optimal
        }
    } finally {
        Pop-Location
    }

    $ZipInfo = Get-Item $ZipPath
    $SizeMB = [math]::Round($ZipInfo.Length / 1MB, 1)
    Write-Host "`nSUCCESS: Built $ZipPath ($SizeMB MB)"
} finally {
    if (Test-Path $WorkRoot) {
        Remove-Item -Path $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
