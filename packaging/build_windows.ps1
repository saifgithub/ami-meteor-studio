<#
Build "AMI Meteor Studio" for Windows: PyInstaller onedir app + Inno Setup installer.

  powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1

Needs: Python 3.12 (python.org, 64-bit, "py" launcher or python on PATH) and Inno Setup 6
(https://jrsoftware.org/isinfo.php; ISCC.exe is looked up on PATH and in Program Files).
Output: dist\AMI Meteor Studio\AMI Meteor Studio.exe  and  dist\AMI-Meteor-Studio-<version>-Setup.exe

Optional code signing (unsigned otherwise), either of:
  $env:WINDOWS_CERT_THUMBPRINT = "<SHA1 thumbprint of a certificate in the Windows cert store>"
  $env:WINDOWS_PFX_PATH = "C:\path\cert.pfx"; $env:WINDOWS_PFX_PASSWORD = "..."
  $env:WINDOWS_TIMESTAMP_URL (default http://timestamp.digicert.com)
Parameters: -SkipInstaller (only the app folder), -Recreate (rebuild the venv).
#>
param([switch]$SkipInstaller, [switch]$Recreate)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

$Version = ((Select-String -Path "pyproject.toml" -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1).Matches[0].Groups[1].Value)
Write-Host "== AMI Meteor Studio $Version"

# ---- venv
$Venv = Join-Path $Root ".venv-build-win"
if ($Recreate -and (Test-Path $Venv)) { Remove-Item -Recurse -Force $Venv }
if (-not (Test-Path "$Venv\Scripts\python.exe")) {
    if (Get-Command py -ErrorAction SilentlyContinue) { & py -3.12 -m venv $Venv }
    else { & python -m venv $Venv }
    if ($LASTEXITCODE -ne 0) { throw "could not create the venv (install Python 3.12 from python.org)" }
}
$Py = "$Venv\Scripts\python.exe"
& $Py -c "import sys,struct; assert sys.version_info[:2]==(3,12), 'use Python 3.12 (pythonnet/pywebview wheels)'; assert struct.calcsize('P')==8, '64-bit Python needed'"
if ($LASTEXITCODE -ne 0) { throw "wrong Python in $Venv" }
& $Py -m pip install --upgrade pip
& $Py -m pip install numpy scipy fastapi uvicorn pillow lz4 zstandard "rawpy>=0.28.0" pywebview pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# ---- icon (committed, regenerate only if missing)
if (-not (Test-Path "packaging\AppIcon.ico")) { & $Py packaging\make_icon.py }

# ---- PyInstaller
if (Test-Path "build\windows") { Remove-Item -Recurse -Force "build\windows" }
if (Test-Path "dist\AMI Meteor Studio") { Remove-Item -Recurse -Force "dist\AMI Meteor Studio" }
& $Py -m PyInstaller --noconfirm --clean --distpath dist --workpath build\windows packaging\ami_meteor_studio_win.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
$Exe = "dist\AMI Meteor Studio\AMI Meteor Studio.exe"
if (-not (Test-Path $Exe)) { throw "$Exe was not produced" }

# ---- signing helper
$Ts = if ($env:WINDOWS_TIMESTAMP_URL) { $env:WINDOWS_TIMESTAMP_URL } else { "http://timestamp.digicert.com" }
function Find-SignTool {
    $c = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $f = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" -ErrorAction SilentlyContinue | Sort-Object FullName | Select-Object -Last 1
    if ($f) { return $f.FullName }
    return $null
}
$SignMode = $null
if ($env:WINDOWS_CERT_THUMBPRINT) { $SignMode = "thumb" } elseif ($env:WINDOWS_PFX_PATH) { $SignMode = "pfx" }
function Sign-File([string]$path) {
    if (-not $SignMode) { return }
    $st = Find-SignTool
    if (-not $st) { throw "signtool.exe not found (install the Windows SDK)" }
    if ($SignMode -eq "thumb") {
        & $st sign /sha1 $env:WINDOWS_CERT_THUMBPRINT /fd SHA256 /tr $Ts /td SHA256 /d "AMI Meteor Studio" $path
    } else {
        & $st sign /f $env:WINDOWS_PFX_PATH /p $env:WINDOWS_PFX_PASSWORD /fd SHA256 /tr $Ts /td SHA256 /d "AMI Meteor Studio" $path
    }
    if ($LASTEXITCODE -ne 0) { throw "signing failed: $path" }
}
if ($SignMode) { Write-Host "== signing the app exe"; Sign-File (Resolve-Path $Exe).Path } else { Write-Host "== no certificate configured: unsigned build (SmartScreen will warn)" }

if ($SkipInstaller) { Write-Host "== done (installer skipped)"; exit 0 }

# ---- Inno Setup
$Iscc = (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
if (-not $Iscc) {
    foreach ($p in @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")) {
        if (Test-Path $p) { $Iscc = $p; break }
    }
}
if (-not $Iscc) { throw "Inno Setup 6 not found (https://jrsoftware.org/isdl.php)" }
& $Iscc "/DAppVersion=$Version" "packaging\ami_meteor_studio.iss"
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
$Setup = "dist\AMI-Meteor-Studio-$Version-Setup.exe"
if (-not (Test-Path $Setup)) { throw "$Setup was not produced" }
if ($SignMode) { Write-Host "== signing the installer"; Sign-File (Resolve-Path $Setup).Path }
Get-Item $Setup | ForEach-Object { "{0}  {1:N1} MB" -f $_.Name, ($_.Length / 1MB) }
