param(
    [switch]$SkipUi,
    [switch]$SkipPyInstaller
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$WorkDir = Join-Path $RepoRoot "build_installer\work"
$DistDir = Join-Path $RepoRoot "build_installer\dist"
$OutDir = Join-Path $RepoRoot "build_installer\output"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PyInstallerExe = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
$IsccExe = @(
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1

if (-not (Test-Path $PyInstallerExe)) { throw "PyInstaller missing at $PyInstallerExe" }
if (-not $IsccExe) { throw "Inno Setup 6 ISCC.exe missing." }

if (-not (Get-Command flutter -ErrorAction SilentlyContinue) -and (Test-Path "D:\downloads\flutter\bin\flutter.bat")) {
    $env:Path = "D:\downloads\flutter\bin;" + $env:Path
}

Write-Host "[1/5] Generating Brady multi-size .ico icon..." -ForegroundColor Cyan
& $PythonExe (Join-Path $RepoRoot "packaging\generate_icon.py")
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed ($LASTEXITCODE)" }

Write-Host "[2/5] Stopping any running Brady Desktop instances..." -ForegroundColor Cyan
& (Join-Path $RepoRoot "launch_brady_desktop.ps1") -Stop

if (-not $SkipUi) {
    Write-Host "[3/5] Rebuilding Flutter Windows Release UI (with first-run setup dialog)..." -ForegroundColor Cyan
    Push-Location (Join-Path $RepoRoot "mobile")
    try {
        flutter build windows --release
        if ($LASTEXITCODE -ne 0) { throw "flutter build windows failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "[3/5] Skipping Flutter UI rebuild (-SkipUi)." -ForegroundColor DarkGray
}

New-Item -ItemType Directory -Force -Path $WorkDir, $DistDir, $OutDir | Out-Null
if (-not $SkipPyInstaller) {
    Write-Host "[4/5] Packaging Python FastAPI Core & Tray Host via PyInstaller..." -ForegroundColor Cyan
    & $PyInstallerExe --noconfirm --clean `
        --workpath $WorkDir `
        --distpath $DistDir `
        (Join-Path $RepoRoot "packaging\brady.spec")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed ($LASTEXITCODE)" }
} else {
    Write-Host "[4/5] Skipping PyInstaller rebuild (-SkipPyInstaller)." -ForegroundColor DarkGray
}

# Hard privacy guard: verify NO personal .env*, *.db*, secrets, private keys, or log files leaked into dist
# Allow only certifi's public Mozilla CA trust bundle (required for HTTPS/TLS verification).
$Leaked = Get-ChildItem -Path $DistDir -Recurse -Force -ErrorAction SilentlyContinue | Where-Object {
    $isCertifiBundle = $_.FullName -like "*\certifi\cacert.pem"
    -not $_.PSIsContainer -and -not $isCertifiBundle -and (
        $_.Name -eq ".env" -or
        $_.Name -like ".env.*" -or
        $_.Extension -in @(".db", ".db-wal", ".db-shm", ".pem", ".key", ".log") -or
        $_.Name -in @("runtime_settings.json", "credentials.json")
    )
}
if ($Leaked) {
    $names = ($Leaked | Select-Object -ExpandProperty FullName) -join "`n"
    throw "PRIVACY GUARD FAILED — forbidden files found in dist:`n$names"
}

# Ensure standard x64 VC++ CRT DLLs sit next to brady_mobile.exe so clean laptops launch Studio cleanly
$UiRelease = Join-Path $RepoRoot "mobile\build\windows\x64\runner\Release"
foreach ($dll in @("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll")) {
    $dst = Join-Path $UiRelease $dll
    if (-not (Test-Path $dst)) {
        $src = Join-Path $DistDir "Brady\_internal\$dll"
        if (-not (Test-Path $src)) {
            $src = Join-Path $env:SystemRoot "System32\$dll"
        }
        if (Test-Path $src) {
            Copy-Item -Path $src -Destination $dst -Force
        }
    }
}

Write-Host "[5/5] Compiling one-click Windows installer via Inno Setup 6..." -ForegroundColor Cyan
$IssPath = Join-Path $RepoRoot "packaging\BradyInstaller.iss"
$FinalExe = Join-Path $OutDir "BradyAI-Setup-2.0.0.exe"
$TempBase = "BradyAI-Setup-2.0.0-tmp"
$TempExe = Join-Path $OutDir "$TempBase.exe"
$IsccOk = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {
    Remove-Item -Path $TempExe -Force -ErrorAction SilentlyContinue
    # Compile to a fresh filename to avoid antivirus/Defender EndUpdateResource error 110 locks on the old exe
    & $IsccExe "/F$TempBase" $IssPath
    if ($LASTEXITCODE -eq 0 -and (Test-Path $TempExe)) {
        for ($mv = 1; $mv -le 4; $mv++) {
            try {
                if (Test-Path $FinalExe) { Remove-Item -Path $FinalExe -Force }
                Move-Item -Path $TempExe -Destination $FinalExe -Force
                $IsccOk = $true
                break
            } catch {
                Start-Sleep -Seconds 2
            }
        }
        if ($IsccOk) { break }
    }
    Write-Warning "Inno Setup attempt $attempt failed (code $LASTEXITCODE) — retrying after antivirus lock delay..."
    Start-Sleep -Seconds 4
}
if (-not $IsccOk) { throw "Inno Setup build failed after 3 attempts (last exit code $LASTEXITCODE). Try excluding $OutDir from Windows Defender." }

$Installer = Get-Item $FinalExe
Write-Host ""
Write-Host "BUILD COMPLETE!" -ForegroundColor Green
Write-Host ("  Installer: {0} ({1:N1} MB)" -f $Installer.FullName, ($Installer.Length / 1MB)) -ForegroundColor Green
