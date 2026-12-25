# Run this script once as Administrator to allow Android phone connections to Brady Core
# over your private LAN / Tailscale network (blocks unsolicited Public Wi-Fi internet access!).

$ErrorActionPreference = "Stop"
$Port = if ($env:BRADY_API_PORT) { [int]$env:BRADY_API_PORT } else { 8765 }
$RuleName = "Brady Core API (TCP $Port)"

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Host "ERROR: Please right-click PowerShell -> 'Run as Administrator', then run .\setup_phone_firewall.ps1" -ForegroundColor Red
    exit 1
}

Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
Get-NetFirewallRule -DisplayName "Brady Core API (TCP 8765)" -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
New-NetFirewallRule `
    -DisplayName $RuleName `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort $Port `
    -RemoteAddress @("LocalSubnet", "100.64.0.0/10") `
    -Action Allow `
    -Profile Private, Domain | Out-Null

Write-Host "SUCCESS: Windows Firewall allows inbound TCP $Port ONLY from LocalSubnet and Tailscale (100.64.0.0/10) on Private/Domain profiles." -ForegroundColor Green
Write-Host ""
Write-Host "Enter one of these URLs in your Brady Android APK (Settings gear icon):" -ForegroundColor Cyan
$ips = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.|192\.168\.56\.)' -and $_.InterfaceAlias -notmatch 'vEthernet|Loopback|VirtualBox|Bluetooth' } |
    Sort-Object @{Expression={ if ($_.IPAddress -match '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.') { 0 } else { 1 } }}, IPAddress
foreach ($entry in $ips) {
    $tag = if ($entry.IPAddress -match '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.') { "TAILSCALE PERMANENT" } else { $entry.InterfaceAlias }
    Write-Host "  - http://$($entry.IPAddress):$Port  ($tag)" -ForegroundColor Yellow
}
Write-Host ""
if (-not (Get-Command tailscale -ErrorAction SilentlyContinue)) {
    Write-Host "Permanent IP tip: Install Tailscale once on PC & Android so the URL NEVER changes:" -ForegroundColor Cyan
    Write-Host "  winget install --id Tailscale.Tailscale -e" -ForegroundColor DarkGray
} else {
    $tsStatus = tailscale status --self --json 2>$null | ConvertFrom-Json -ErrorAction SilentlyContinue
    if ($tsStatus -and $tsStatus.Self -and $tsStatus.Self.DNSName) {
        $dns = $tsStatus.Self.DNSName.TrimEnd(".")
        Write-Host "  - http://${dns}:8765  (TAILSCALE MagicDNS PERMANENT)" -ForegroundColor Green
    }
}
