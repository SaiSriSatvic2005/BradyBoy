# Run this script once as Administrator to allow Android phone connections to Brady Core on TCP 8765
# across both Private (Home Wi-Fi) and Public (Phone Hotspot) networks.

$ErrorActionPreference = "Stop"
$RuleName = "Brady Core API (TCP 8765)"

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Host "ERROR: Please right-click PowerShell -> 'Run as Administrator', then run .\setup_phone_firewall.ps1" -ForegroundColor Red
    exit 1
}

Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
New-NetFirewallRule `
    -DisplayName $RuleName `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort 8765 `
    -Action Allow `
    -Profile Any | Out-Null

Write-Host "SUCCESS: Windows Firewall now allows inbound TCP 8765 on ALL profiles (Private, Public, Domain)." -ForegroundColor Green
Write-Host ""
Write-Host "Enter one of these URLs in your Brady Android APK (Settings gear icon):" -ForegroundColor Cyan
$ips = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.|192\.168\.56\.)' -and $_.InterfaceAlias -notmatch 'vEthernet|Loopback|VirtualBox|Bluetooth|Ethernet 3' } |
    Sort-Object @{Expression={ if ($_.IPAddress -match '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.') { 0 } else { 1 } }}, IPAddress
foreach ($entry in $ips) {
    $tag = if ($entry.IPAddress -match '^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.') { "TAILSCALE PERMANENT" } else { $entry.InterfaceAlias }
    Write-Host "  - http://$($entry.IPAddress):8765  ($tag)" -ForegroundColor Yellow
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
