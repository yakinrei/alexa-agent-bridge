# Stops all hidden Alexa Agent Bridge background processes cleanly (Windows PowerShell 5.1)

$ErrorActionPreference = "SilentlyContinue"
$BridgeDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Port = "8787"
$EnvFile = Join-Path $BridgeDir ".env"
if (Test-Path $EnvFile) {
    foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
        if ($line -match "^\s*BRIDGE_PORT\s*=\s*(\d+)") {
            $Port = $matches[1]
            break
        }
    }
}

$stopped = 0

# 1. Stop watchdog.ps1 background PowerShell process
Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" | Where-Object {
    $_.CommandLine -and $_.CommandLine -like "*watchdog.ps1*" -and $_.ProcessId -ne $PID
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force
    Write-Host "[OK] Stopped watchdog.ps1 (PID $($_.ProcessId))" -ForegroundColor Green
    $stopped++
}

# 2. Stop server.py listening on BRIDGE_PORT
Get-NetTCPConnection -LocalPort ([int]$Port) -State Listen | ForEach-Object {
    Stop-Process -Id $_.OwningProcess -Force
    Write-Host "[OK] Stopped server.py on port $Port (PID $($_.OwningProcess))" -ForegroundColor Green
    $stopped++
}

# 2b. Stop local alexa-remote2 TTS daemon listening on ALEXA_REMOTE_PORT (default 8788)
$RemotePort = "8788"
if (Test-Path $EnvFile) {
    foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
        if ($line -match "^\s*ALEXA_REMOTE_PORT\s*=\s*(\d+)") {
            $RemotePort = $matches[1]
            break
        }
    }
}
Get-NetTCPConnection -LocalPort ([int]$RemotePort) -State Listen | ForEach-Object {
    Stop-Process -Id $_.OwningProcess -Force
    Write-Host "[OK] Stopped alexa-remote2 daemon on port $RemotePort (PID $($_.OwningProcess))" -ForegroundColor Green
    $stopped++
}

# 3. Stop cloudflared
Get-Process -Name "cloudflared" | ForEach-Object {
    Stop-Process -Id $_.Id -Force
    Write-Host "[OK] Stopped cloudflared (PID $($_.Id))" -ForegroundColor Green
    $stopped++
}

if ($stopped -eq 0) {
    Write-Host "[INFO] No Alexa Agent Bridge background processes were running." -ForegroundColor Yellow
} else {
    Write-Host "[DONE] Stopped $stopped process(es)." -ForegroundColor Green
}
