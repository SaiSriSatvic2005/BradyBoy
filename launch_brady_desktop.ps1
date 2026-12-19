param(
    [switch]$Rebuild,
    [switch]$Clean,
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Runner = if (Test-Path $PythonW) { $PythonW } else { $PythonExe }
$DesktopExe = Join-Path $RepoRoot "mobile\build\windows\x64\runner\Release\brady_mobile.exe"
$DartBundle = Join-Path $RepoRoot "mobile\build\windows\x64\runner\Release\data\app.so"
$LogDir = Join-Path $RepoRoot "logs"
$HostLog = Join-Path $LogDir "desktop_host.log"
$CoreLog = Join-Path $LogDir "desktop_core.log"

function Stop-BradyProcesses {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and (
            ($_.Name -match '^(python|pythonw|brady_mobile)' -and
             $_.CommandLine -match '(-m\s+interfaces\.windows_node\.desktop_host|-m\s+interfaces\.api(\s|$)|brady_mobile\.exe)') -or
            ($_.Name -ieq 'Brady.exe' -and $_.ExecutablePath -match 'Brady AI Assistant')
        )
    } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 400
}

function Find-FlutterBin {
    $cmd = Get-Command flutter -ErrorAction SilentlyContinue
    if ($cmd) { return Split-Path -Parent $cmd.Source }
    $candidates = @(
        "D:\downloads\flutter\bin",
        "C:\flutter\bin",
        (Join-Path $env:LOCALAPPDATA "flutter\bin"),
        (Join-Path $env:USERPROFILE "flutter\bin")
    )
    foreach ($dir in $candidates) {
        if (Test-Path (Join-Path $dir "flutter.bat")) {
            return $dir
        }
    }
    return $null
}

Write-Host "[1/4] Stopping any previous Brady Desktop instances..." -ForegroundColor Cyan
Stop-BradyProcesses
if ($Stop) {
    Write-Host "Stopped Brady Desktop cleanly." -ForegroundColor Green
    exit 0
}

if ($Clean) { $Rebuild = $true }
if ($Rebuild -or -not (Test-Path $DesktopExe)) {
    $FlutterBin = Find-FlutterBin
    if (-not $FlutterBin) {
        throw "Flutter SDK not found. Expected D:\downloads\flutter\bin\flutter.bat or 'flutter' on PATH."
    }
    $env:Path = "$FlutterBin;" + $env:Path
    $MobileDir = Join-Path $RepoRoot "mobile"
    Write-Host "[2/4] Rebuilding Brady Desktop UI via Flutter ($FlutterBin)..." -ForegroundColor Cyan
    Push-Location $MobileDir
    try {
        if ($Clean) {
            flutter clean
            if ($LASTEXITCODE -ne 0) { throw "flutter clean failed ($LASTEXITCODE)." }
        }
        flutter build windows --release
        if ($LASTEXITCODE -ne 0) { throw "flutter build windows failed ($LASTEXITCODE)." }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "[2/4] Using existing Desktop UI build (run '.\launch_brady_desktop.ps1 -Rebuild' after UI edits)." -ForegroundColor DarkGray
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
Write-Host "[3/4] Starting Brady FastAPI Core, System Tray & Alt+Space hotkey..." -ForegroundColor Cyan
Start-Process -FilePath $Runner -ArgumentList "-m interfaces.windows_node.desktop_host" -WorkingDirectory $RepoRoot -WindowStyle Hidden

$Deadline = (Get-Date).AddSeconds(25)
$CoreUp = $false
while ((Get-Date) -lt $Deadline) {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:8765/health" -TimeoutSec 2
        if ($resp.status -eq "ok") {
            $CoreUp = $true
            break
        }
    } catch {}
    Start-Sleep -Milliseconds 350
}

if (-not $CoreUp) {
    Write-Host "ERROR: Brady Core did not become ready within 25s." -ForegroundColor Red
    foreach ($lf in @($HostLog, $CoreLog)) {
        if (Test-Path $lf) {
            Write-Host "--- Tail of $lf ---" -ForegroundColor Yellow
            Get-Content $lf -Tail 15
        }
    }
    exit 1
}

# Wait briefly for UI executable launch
$UiDeadline = (Get-Date).AddSeconds(8)
$UiProc = $null
while ((Get-Date) -lt $UiDeadline) {
    $UiProc = Get-Process -Name "brady_mobile" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($UiProc) { break }
    Start-Sleep -Milliseconds 250
}

$BuildTime = if (Test-Path $DartBundle) { (Get-Item $DartBundle).LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss") } else { "unknown" }
$ExeTime = if (Test-Path $DesktopExe) { (Get-Item $DesktopExe).LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss") } else { "unknown" }
$LanUrls = @()
try {
    $LanIps = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.|192\.168\.56\.)' -and $_.InterfaceAlias -notmatch 'vEthernet|Loopback|VirtualBox|Bluetooth|Ethernet 3' } |
        Select-Object -ExpandProperty IPAddress -Unique
    foreach ($ip in $LanIps) { $LanUrls += "http://${ip}:8765" }
} catch {}
Write-Host "[4/4] Brady Desktop is LIVE!" -ForegroundColor Green
Write-Host "  - API Core:    http://127.0.0.1:8765 (healthy)"
if ($LanUrls.Count -gt 0) {
    Write-Host "  - Phone URL:   $($LanUrls -join '  |  ')  (use in Brady Android APK)" -ForegroundColor Cyan
}
Write-Host "  - UI Bundle:   $DartBundle (UPDATED: $BuildTime)" -ForegroundColor Green
Write-Host "  - Host Stub:   $DesktopExe (C++ wrapper: $ExeTime; only updates on C++ edits)" -ForegroundColor DarkGray
if ($UiProc) {
    Write-Host "  - Window PID:  $($UiProc.Id) (Press Alt+Space anytime to focus)"
} else {
    Write-Host "  - Note: Desktop window can also be opened anytime by double-clicking $DesktopExe" -ForegroundColor Yellow
}
Write-Host "  - Logs:        $CoreLog"
