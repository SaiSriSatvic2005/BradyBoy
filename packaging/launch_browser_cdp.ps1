param(
    [ValidateSet("brave", "chrome", "edge")]
    [string]$Browser = "brave",
    [int]$Port = 9222
)

$ErrorActionPreference = "Stop"

$Candidates = switch ($Browser) {
    "brave" {
        @(
            "$env:ProgramFiles\BraveSoftware\Brave-Browser\Application\brave.exe",
            "${env:ProgramFiles(x86)}\BraveSoftware\Brave-Browser\Application\brave.exe",
            "$env:LocalAppData\BraveSoftware\Brave-Browser\Application\brave.exe"
        )
    }
    "chrome" {
        @(
            "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
            "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
            "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
        )
    }
    "edge" {
        @(
            "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
            "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
        )
    }
}

$Exe = $Candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Exe) {
    throw "Could not find $Browser executable."
}

$Args = @(
    "--remote-debugging-port=$Port",
    "--remote-allow-origins=http://127.0.0.1:$Port"
)
Write-Host "Launching $Browser with Brady CDP Bridge on 127.0.0.1:$Port..." -ForegroundColor Cyan
Start-Process -FilePath $Exe -ArgumentList $Args
Write-Host "Note: Close existing $Browser windows first if the port does not activate." -ForegroundColor DarkGray
