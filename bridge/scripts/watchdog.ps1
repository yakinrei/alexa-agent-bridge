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
$TunnelProvider = (Read-DotEnvValue "TUNNEL_PROVIDER").ToLower()
if (-not $TunnelProvider) { $TunnelProvider = "cloudflared" }
$RemotePort = Read-DotEnvValue "ALEXA_REMOTE_PORT"
if (-not $RemotePort) { $RemotePort = "8788" }
$TtsProvider = (Read-DotEnvValue "TTS_PROVIDER").ToLower()
if (-not $TtsProvider) { $TtsProvider = "auto" }
$PluginRoot = Split-Path -Parent $BridgeDir
$DaemonScript = Join-Path $PluginRoot "scripts\alexa-remote-daemon.js"
$CookiePath = Join-Path $env:USERPROFILE ".alexa-agent-bridge\local-tts\alexa-cookie.json"

function Check-And-HealLocalTts {
    if ($TtsProvider -notin @("auto", "alexa_remote")) { return }
    if (-not (Test-Path $DaemonScript)) { return }
    if (-not (Test-Path $CookiePath) -and $TtsProvider -ne "alexa_remote") { return }

    $remoteHealth = $null
    try {
        $remoteHealth = Invoke-RestMethod "http://127.0.0.1:$RemotePort/health" -TimeoutSec 3
    } catch {
        $remoteHealth = $null
    }

    if (-not $remoteHealth) {
        Write-WatchdogLog "[HEAL-TTS] Local alexa-remote2 daemon not responding on port $RemotePort; starting hidden..."
        $NodeCmd = Get-Command node -ErrorAction SilentlyContinue
        if ($NodeCmd) {
            Start-Process -FilePath $NodeCmd.Source -ArgumentList @($DaemonScript, "--serve") -WorkingDirectory $PluginRoot -WindowStyle Hidden | Out-Null
            Start-Sleep -Seconds 2
            try { $remoteHealth = Invoke-RestMethod "http://127.0.0.1:$RemotePort/health" -TimeoutSec 4 } catch { }
        }
        if (-not $remoteHealth) { return }
    }

    if ($remoteHealth.ready -eq $true) { return }

    if ($remoteHealth.loginRequired -eq $true -or -not $remoteHealth.cookieExists) {
        if ($remoteHealth.loginProxyActive -eq $true) { return }
        Write-WatchdogLog "[HEAL-TTS] Amazon session expired/missing; opening browser login page once for the user..."
        try {
            $res = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$RemotePort/login/open" -ContentType "application/json" -Body '{"openBrowser":true}' -TimeoutSec 5
            Write-WatchdogLog "[HEAL-TTS] login/open -> started=$($res.started) cooldown=$($res.cooldown) url=$($res.loginUrl)"
        } catch {
            Write-WatchdogLog "[HEAL-TTS] login/open failed: $($_.Exception.Message)"
        }
        return
    }

    Write-WatchdogLog "[HEAL-TTS] Daemon alive but ready=false (error=$($remoteHealth.lastError)); calling /reload..."
    try {
        $rel = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$RemotePort/reload" -TimeoutSec 10
        Write-WatchdogLog "[HEAL-TTS] /reload ok=$($rel.ok) device=$($rel.selectedDevice.name)"
    } catch {
        Write-WatchdogLog "[HEAL-TTS] /reload failed: $($_.Exception.Message)"
    }
}

if ($Once) {
    Write-WatchdogLog "[WATCHDOG] One-shot mode (-Once): checks once, heals once if broken, and exits."
} else {
    Write-WatchdogLog "[WATCHDOG] Started (interval=${IntervalSeconds}s, port=$Port, remotePort=$RemotePort)"
}
$ConsecutiveFails = 0

while ($true) {
    Check-And-HealLocalTts

    $localOk = $false
    $cfOk = $false
    $publicOk = $false

    try {
        $resp = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 4
        if ($resp.ok -eq $true) { $localOk = $true }
    } catch {
        $localOk = $false
    }

    if ($TunnelProvider -eq "tailscale") {
        $tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
        $tsExe = if ($tsCmd) { $tsCmd.Source } elseif (Test-Path "C:\Program Files\Tailscale\tailscale.exe") { "C:\Program Files\Tailscale\tailscale.exe" } else { "" }
        if ($tsExe) {
            try {
                $fs = (& $tsExe funnel status 2>$null) -join "`n"
                if ($fs -match "Funnel on") { $cfOk = $true }
            } catch { $cfOk = $false }
        }
    } elseif (Get-Process -Name "cloudflared" -ErrorAction SilentlyContinue) {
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
        Write-WatchdogLog "[ALERT] fail #$ConsecutiveFails -> local=$localOk tunnel($TunnelProvider)=$cfOk public=$publicOk"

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
