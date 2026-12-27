# Auto-heal Watchdog for Alexa Agent Bridge (Windows PowerShell 5.1)
# Checks local server.py, cloudflared, and public tunnel URL every IntervalSeconds.
# On failure, invokes start.ps1 and logs every line of output to bridge/watchdog.log.

param(
    [int]$IntervalSeconds = 120,
    [switch]$Once
)

$ErrorActionPreference = "Continue"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BridgeDir = Split-Path -Parent $ScriptDir
$StartScript = Join-Path $ScriptDir "start.ps1"
$UrlFile = Join-Path $BridgeDir "last_tunnel_url.txt"
$LogFile = Join-Path $BridgeDir "watchdog.log"
$EnvFile = Join-Path $BridgeDir ".env"

function Write-WatchdogLog([string]$Message) {
    $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    Write-Host $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

function Read-DotEnvValue([string]$Key) {
    if (-not (Test-Path $EnvFile)) { return "" }
    foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
        $s = $line.Trim()
        if ($s -and -not $s.StartsWith("#") -and $s.Contains("=")) {
            $parts = $s.Split("=", 2)
            if ($parts[0].Trim() -eq $Key) {
                return $parts[1].Trim().Trim('"').Trim("'")
            }
        }
    }
    return ""
}

$Port = Read-DotEnvValue "BRIDGE_PORT"
if (-not $Port) { $Port = "8787" }

if ($Once) {
    Write-WatchdogLog "[WATCHDOG] One-shot mode (-Once): checks once, heals once if broken, and exits."
} else {
    Write-WatchdogLog "[WATCHDOG] Started (interval=${IntervalSeconds}s, port=$Port)"
}
$ConsecutiveFails = 0

while ($true) {
    $localOk = $false
    $cfOk = $false
    $publicOk = $false

    try {
        $resp = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 4
        if ($resp.ok -eq $true) { $localOk = $true }
    } catch {
        $localOk = $false
    }

    if (Get-Process -Name "cloudflared" -ErrorAction SilentlyContinue) {
        $cfOk = $true
    }

    $lastAlexaUrl = ""
    if (Test-Path $UrlFile) {
        $lastAlexaUrl = (Get-Content $UrlFile -Raw -ErrorAction SilentlyContinue).Trim()
    }
    if ($lastAlexaUrl -and $localOk -and $cfOk) {
        $healthUrl = $lastAlexaUrl -replace "/alexa$", "/health"
        try {
            $pubResp = Invoke-RestMethod $healthUrl -TimeoutSec 8
            if ($pubResp.ok -eq $true) { $publicOk = $true }
        } catch {
            $publicOk = $false
        }
    }

    if ($localOk -and $cfOk -and $publicOk) {
        if ($ConsecutiveFails -gt 0) {
            Write-WatchdogLog "[OK] Recovered ($lastAlexaUrl)."
        }
        $ConsecutiveFails = 0
    } else {
        $ConsecutiveFails++
        Write-WatchdogLog "[ALERT] fail #$ConsecutiveFails -> local=$localOk cloudflared=$cfOk public=$publicOk"

        if ($Once -or (-not $localOk) -or (-not $cfOk) -or ($ConsecutiveFails -ge 2)) {
            Write-WatchdogLog "[HEAL] Running start.ps1 to restore services and update Amazon..."
            try {
                # Run start.ps1 in-process so no extra console window ever flashes.
                $cureOutput = & $StartScript 2>&1
                foreach ($line in $cureOutput) {
                    Write-WatchdogLog "[HEAL-OUT] $line"
                }
                Write-WatchdogLog "[HEAL] Completed with exit code=$LASTEXITCODE"
                $ConsecutiveFails = 0
            } catch {
                Write-WatchdogLog "[ERROR] Heal failed: $($_.Exception.Message)"
            }
        }
    }

    if ($Once) { break }
    Start-Sleep -Seconds $IntervalSeconds
}
