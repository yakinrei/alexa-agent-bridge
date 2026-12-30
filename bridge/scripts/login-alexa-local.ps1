# One-time setup & login launcher for Local Unlimited Alexa TTS (alexa-remote2)
# Windows PowerShell 5.1 compatible.

$ErrorActionPreference = "Stop"
$env:NODE_OPTIONS = "--use-system-ca"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BridgeDir = Split-Path -Parent $ScriptDir
$PluginRoot = Split-Path -Parent $BridgeDir
$DaemonScript = Join-Path $PluginRoot "scripts\alexa-remote-daemon.js"
$TtsHome = Join-Path $env:USERPROFILE ".alexa-agent-bridge\local-tts"
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

Write-Host "=== Alexa Agent Bridge — Local Unlimited TTS Setup ===" -ForegroundColor Cyan

if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] Node.js 22+ is required. Install from https://nodejs.org/" -ForegroundColor Red
    exit 1
}

if (-not (Test-Path $TtsHome)) {
    New-Item -ItemType Directory -Path $TtsHome -Force | Out-Null
}

$PkgPath = Join-Path $TtsHome "package.json"
if (-not (Test-Path $PkgPath)) {
    [System.IO.File]::WriteAllText(
        $PkgPath,
        '{"name":"alexa-agent-bridge-local-tts","private":true,"version":"1.0.0","dependencies":{}}',
        $Utf8NoBom
    )
}

if (-not (Test-Path (Join-Path $TtsHome "node_modules\alexa-remote2"))) {
    Write-Host "[..] Installing alexa-remote2 in $TtsHome ..." -ForegroundColor Yellow
    Push-Location $TtsHome
    try {
        npm install --no-audit --no-fund alexa-remote2
        if ($LASTEXITCODE -ne 0) { throw "npm install failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}

Write-Host "[..] Starting one-time Amazon login proxy..." -ForegroundColor Yellow
Write-Host "     Sign in to your Amazon account in the browser window that opens." -ForegroundColor Gray
Write-Host "     Your password is NEVER saved by this script." -ForegroundColor Gray
node $DaemonScript --login
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Login did not complete." -ForegroundColor Red
    exit $LASTEXITCODE
}

# Start the background daemon hidden (zero flashing console)
$NodeExe = (Get-Command node).Source
$Old = Get-NetTCPConnection -LocalPort 8788 -State Listen -ErrorAction SilentlyContinue
if ($Old) {
    $Old.OwningProcess | Select-Object -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 400
}
Start-Process -FilePath $NodeExe -ArgumentList @($DaemonScript, "--serve") -WorkingDirectory $PluginRoot -WindowStyle Hidden | Out-Null
Start-Sleep -Seconds 2
try {
    $h = Invoke-RestMethod -Uri "http://127.0.0.1:8788/health" -TimeoutSec 3
    Write-Host "[OK] Local Alexa TTS daemon running! Device: $($h.selectedDevice.name) (ready=$($h.ready))" -ForegroundColor Green
} catch {
    Write-Host "[WARN] Daemon started, but /health did not respond yet. Check logs\notifier.log." -ForegroundColor Yellow
}
