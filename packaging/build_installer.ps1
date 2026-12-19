$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$WorkDir = Join-Path $RepoRoot "build_installer\work"
$DistDir = Join-Path $RepoRoot "build_installer\dist"
$OutDir = Join-Path $RepoRoot "build_installer\output"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PyInstallerExe = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
$IsccExe = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"

if (-not (Test-Path $PyInstallerExe)) { throw "PyInstaller missing at $PyInstallerExe" }
if (-not (Test-Path $IsccExe)) { throw "Inno Setup 6 ISCC.exe missing at $IsccExe" }

$env:Path = "D:\downloads\flutter\bin;" + $env:Path

Write-Host "[1/5] Generating Brady multi-size .ico icon..." -ForegroundColor Cyan
& $PythonExe (Join-Path $RepoRoot "packaging\generate_icon.py")
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed ($LASTEXITCODE)" }

Write-Host "[2/5] Stopping any running Brady Desktop instances..." -ForegroundColor Cyan
& (Join-Path $RepoRoot "launch_brady_desktop.ps1") -Stop

Write-Host "[3/5] Rebuilding Flutter Windows Release UI (with first-run setup dialog)..." -ForegroundColor Cyan
Push-Location (Join-Path $RepoRoot "mobile")
try {
    flutter build windows --release
    if ($LASTEXITCODE -ne 0) { throw "flutter build windows failed ($LASTEXITCODE)" }
} finally {
    Pop-Location
}

Write-Host "[4/5] Packaging Python FastAPI Core & Tray Host via PyInstaller..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $WorkDir, $DistDir, $OutDir | Out-Null
& $PyInstallerExe --noconfirm --clean `
    --workpath $WorkDir `
    --distpath $DistDir `
    (Join-Path $RepoRoot "packaging\brady.spec")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed ($LASTEXITCODE)" }

# Hard privacy guard: verify NO personal .env, *.db, or log files leaked into dist
$Leaked = Get-ChildItem -Path $DistDir -Recurse -Force -ErrorAction SilentlyContinue | Where-Object {
    -not $_.PSIsContainer -and ($_.Name -eq ".env" -or $_.Extension -eq ".db" -or $_.Name -eq "runtime_settings.json" -or $_.Extension -eq ".log")
}
if ($Leaked) {
    $names = ($Leaked | Select-Object -ExpandProperty FullName) -join "`n"
    throw "PRIVACY GUARD FAILED — forbidden files found in dist:`n$names"
}

Write-Host "[5/5] Compiling one-click Windows installer via Inno Setup 6..." -ForegroundColor Cyan
& $IsccExe (Join-Path $RepoRoot "packaging\BradyInstaller.iss")
if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed ($LASTEXITCODE)" }

$Installer = Get-Item (Join-Path $OutDir "BradyAI-Setup-2.0.0.exe")
Write-Host ""
Write-Host "BUILD COMPLETE!" -ForegroundColor Green
Write-Host ("  Installer: {0} ({1:N1} MB)" -f $Installer.FullName, ($Installer.Length / 1MB)) -ForegroundColor Green
