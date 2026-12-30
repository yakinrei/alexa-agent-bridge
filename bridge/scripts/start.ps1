# Alexa Agent Bridge Launcher (Windows PowerShell 5.1)
# Detects Python & cloudflared, syncs Antigravity env vars if present, starts server + tunnel,
# and updates the Alexa Skill HTTPS endpoint automatically via ASK CLI when configured.

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$BridgeDir = Split-Path -Parent $ScriptDir
$EnvFile = Join-Path $BridgeDir ".env"
$LogFile = Join-Path $BridgeDir "cloudflared.log"
$UrlFile = Join-Path $BridgeDir "last_tunnel_url.txt"
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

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

function Set-DotEnvValues([hashtable]$Updates) {
    if (-not (Test-Path $EnvFile) -or $Updates.Count -eq 0) { return }
    $lines = [System.IO.File]::ReadAllLines($EnvFile)
    $out = New-Object System.Collections.Generic.List[string]
    $seen = @{}
    foreach ($line in $lines) {
        $s = $line.Trim()
        if ($s -and -not $s.StartsWith("#") -and $s.Contains("=")) {
            $k = $s.Split("=", 2)[0].Trim()
            if ($Updates.ContainsKey($k)) {
                $out.Add("$k=$($Updates[$k])")
                $seen[$k] = $true
                continue
            }
        }
        $out.Add($line)
    }
    foreach ($k in $Updates.Keys) {
        if (-not $seen.ContainsKey($k)) {
            $out.Add("$k=$($Updates[$k])")
        }
    }
    [System.IO.File]::WriteAllText($EnvFile, (($out -join "`n") + "`n"), $Utf8NoBom)
}

function Find-PythonInvocation {
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        foreach ($ver in @("-3.12", "-3.13", "-3.11", "-3")) {
            & $pyCmd.Source $ver -c "import sys; assert sys.version_info >= (3, 10)" 2>$null | Out-Null
            if ($LASTEXITCODE -eq 0) {
                return @{ Exe = $pyCmd.Source; Args = @($ver) }
            }
        }
    }
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        & $pythonCmd.Source -c "import sys; assert sys.version_info >= (3, 10)" 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) {
            return @{ Exe = $pythonCmd.Source; Args = @() }
        }
    }
    return $null
}

function Find-Cloudflared {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        "C:\Program Files (x86)\cloudflared\cloudflared.exe",
        "C:\Program Files\cloudflared\cloudflared.exe",
        (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\cloudflared.exe")
    )
    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path)) { return $path }
    }
    return ""
}

if (-not (Test-Path $EnvFile)) {
    Write-Host "[ERROR] Missing $EnvFile. Copy bridge/.env.example to bridge/.env or run /alexa-setup." -ForegroundColor Red
    exit 1
}

$Port = Read-DotEnvValue "BRIDGE_PORT"
if (-not $Port) { $Port = "8787" }
$SkillId = Read-DotEnvValue "ALEXA_SKILL_ID"
$Locale = Read-DotEnvValue "BRIDGE_LOCALE"
if (-not $Locale) { $Locale = "en-US" }
$ConsoleLocale = $Locale.Replace("-", "_")

# Sync live Antigravity credentials into .env when launched inside an Antigravity environment.
$EnvUpdates = @{}
if ($env:ANTIGRAVITY_LS_ADDRESS) { $EnvUpdates["ANTIGRAVITY_LS_ADDRESS"] = $env:ANTIGRAVITY_LS_ADDRESS }
if ($env:ANTIGRAVITY_CSRF_TOKEN) { $EnvUpdates["ANTIGRAVITY_CSRF_TOKEN"] = $env:ANTIGRAVITY_CSRF_TOKEN }
if ($EnvUpdates.Count -gt 0) {
    Set-DotEnvValues $EnvUpdates
    Write-Host "[OK] Synced live Antigravity session credentials to .env." -ForegroundColor Green
}

Write-Host "=== Alexa Agent Bridge ===" -ForegroundColor Cyan

# 0. Pre-check the active backend (binary, auth vars, and PROJECTS_BASE_DIR)
$Backend = (Read-DotEnvValue "BACKEND").ToLower()
if (-not $Backend) { $Backend = "antigravity" }
$ProjectsBase = Read-DotEnvValue "PROJECTS_BASE_DIR"
$BackendsGuide = Join-Path (Split-Path -Parent $BridgeDir) "skills\alexa-setup\references\backends-setup.md"

Write-Host "[INFO] Active backend: $Backend" -ForegroundColor Cyan
if ($Backend -eq "antigravity") {
    $lsAddr = Read-DotEnvValue "ANTIGRAVITY_LS_ADDRESS"
    $csrf = Read-DotEnvValue "ANTIGRAVITY_CSRF_TOKEN"
    if (-not $lsAddr -or -not $csrf) {
        Write-Host "[WARN] ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN is empty in bridge/.env." -ForegroundColor Yellow
        Write-Host "       Open Antigravity and run /alexa-setup (or start this script from inside Antigravity)." -ForegroundColor Yellow
    } else {
        Write-Host "[OK] Antigravity credentials present in bridge/.env." -ForegroundColor Green
    }
} elseif ($Backend -in @("dsh", "claude", "codex")) {
    $binKey = @{ dsh = "DSH_BIN"; claude = "CLAUDE_BIN"; codex = "CODEX_BIN" }[$Backend]
    $pkgName = @{ dsh = "@deepseek-ai/dsh"; claude = "@anthropic-ai/claude-code"; codex = "@openai/codex" }[$Backend]
    $binVal = Read-DotEnvValue $binKey
    if (-not $binVal) { $binVal = $Backend }

    $binFound = $false
    if (Get-Command $binVal -ErrorAction SilentlyContinue) {
        $binFound = $true
    } elseif (Test-Path $binVal) {
        $binFound = $true
    }

    if ($binFound) {
        Write-Host "[OK] CLI binary found for ${Backend}: $binVal" -ForegroundColor Green
    } else {
        Write-Host "[WARN] CLI binary '$binVal' was not found on PATH." -ForegroundColor Yellow
        Write-Host "       Install it once in PowerShell:" -ForegroundColor Yellow
        Write-Host "         `$env:NODE_OPTIONS='--use-system-ca'; npm install -g $pkgName" -ForegroundColor Gray
        Write-Host "       Or set $binKey=<full path> in bridge/.env." -ForegroundColor Gray
        Write-Host "       Beginner guide: $BackendsGuide" -ForegroundColor Gray
    }

    if (-not $ProjectsBase) {
        Write-Host "[WARN] PROJECTS_BASE_DIR is empty in bridge/.env — CLI backend won't auto-discover project folders." -ForegroundColor Yellow
        Write-Host "       Set PROJECTS_BASE_DIR=C:\path\to\your\projects in bridge/.env (or map paths in bridge/config.json)." -ForegroundColor Gray
    } elseif (-not (Test-Path $ProjectsBase)) {
        Write-Host "[WARN] PROJECTS_BASE_DIR does not exist: $ProjectsBase" -ForegroundColor Yellow
    } else {
        Write-Host "[OK] PROJECTS_BASE_DIR found: $ProjectsBase" -ForegroundColor Green
    }
} else {
    Write-Host "[WARN] Unknown BACKEND='$Backend'. Supported: antigravity, dsh, claude, codex." -ForegroundColor Yellow
}

# 1. Start bridge/server.py if not already listening
$ServerUp = $false
try {
    $null = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2
    $ServerUp = $true
} catch {
    $ServerUp = $false
}

if ($ServerUp) {
    Write-Host "[OK] server.py is already running on port $Port." -ForegroundColor Green
} else {
    $Py = Find-PythonInvocation
    if (-not $Py) {
        Write-Host "[ERROR] Python 3.10+ not found. Install Python from https://www.python.org/ or winget install Python.Python.3.12." -ForegroundColor Red
        exit 1
    }
    $pyArgs = @($Py.Args) + @("server.py")
    Write-Host "[..] Starting server.py on port $Port..." -ForegroundColor Yellow
    Start-Process -FilePath $Py.Exe -ArgumentList $pyArgs -WorkingDirectory $BridgeDir -WindowStyle Hidden | Out-Null

    $Ready = $false
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            $null = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2
            $Ready = $true
            break
        } catch { }
    }
    if (-not $Ready) {
        Write-Host "[ERROR] server.py did not respond at http://127.0.0.1:$Port/health. Check bridge/server.log." -ForegroundColor Red
        exit 1
    }
    Write-Host "[OK] server.py started." -ForegroundColor Green
}

# 1b. Start local alexa-remote2 TTS daemon if cookie is configured (unlimited Echo TTS)
$CookiePath = Join-Path $env:USERPROFILE ".alexa-agent-bridge\local-tts\alexa-cookie.json"
$DaemonScript = Join-Path (Split-Path -Parent $BridgeDir) "scripts\alexa-remote-daemon.js"
$RemotePort = Read-DotEnvValue "ALEXA_REMOTE_PORT"
if (-not $RemotePort) { $RemotePort = "8788" }
if ((Test-Path $CookiePath) -and (Test-Path $DaemonScript)) {
    $RemoteUp = $false
    try {
        $null = Invoke-RestMethod "http://127.0.0.1:$RemotePort/health" -TimeoutSec 2
        $RemoteUp = $true
    } catch { $RemoteUp = $false }
    if ($RemoteUp) {
        Write-Host "[OK] local alexa-remote2 TTS daemon is already running on port $RemotePort." -ForegroundColor Green
    } else {
        $NodeCmd = Get-Command node -ErrorAction SilentlyContinue
        if ($NodeCmd) {
            Start-Process -FilePath $NodeCmd.Source -ArgumentList @($DaemonScript, "--serve") -WorkingDirectory (Split-Path -Parent $BridgeDir) -WindowStyle Hidden | Out-Null
            Write-Host "[OK] Started local alexa-remote2 TTS daemon on port $RemotePort." -ForegroundColor Green
        }
    }
}

# 2. Ensure tunnel is running (Tailscale Funnel fixed URL or Cloudflare quick tunnel)
$TunnelProvider = (Read-DotEnvValue "TUNNEL_PROVIDER").ToLower()
if (-not $TunnelProvider) { $TunnelProvider = "cloudflared" }
$CertType = "Wildcard"
$TunnelUrl = ""

if ($TunnelProvider -eq "tailscale") {
    $tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
    $TsExe = if ($tsCmd) { $tsCmd.Source } elseif (Test-Path "C:\Program Files\Tailscale\tailscale.exe") { "C:\Program Files\Tailscale\tailscale.exe" } else { "" }
    if (-not $TsExe) {
        Write-Host "[ERROR] Tailscale not found. Install with: winget install --id Tailscale.Tailscale -e --source winget" -ForegroundColor Red
        exit 1
    }
    $OldCf = Get-Process -Name "cloudflared" -ErrorAction SilentlyContinue
    if ($OldCf) { $OldCf | Stop-Process -Force -ErrorAction SilentlyContinue }

    Write-Host "[..] Ensuring Tailscale Funnel on HTTPS 443 -> 127.0.0.1:$Port..." -ForegroundColor Yellow
    $null = & $TsExe set --unattended 2>&1
    $null = & $TsExe funnel --bg --https=443 "http://127.0.0.1:$Port" 2>&1
    $st = (& $TsExe status --json 2>$null | ConvertFrom-Json)
    $dnsName = [string]$st.Self.DNSName
    $dnsName = $dnsName.TrimEnd(".")
    if (-not $dnsName) {
        Write-Host "[ERROR] Could not read Tailscale DNS name. Ensure you are logged in (tailscale up)." -ForegroundColor Red
        exit 1
    }
    $TunnelUrl = "https://$dnsName"
    $CertType = "Trusted"
} else {
    $CloudflaredExe = Find-Cloudflared
    if (-not $CloudflaredExe) {
        Write-Host "[ERROR] cloudflared not found. Install with:" -ForegroundColor Red
        Write-Host "  winget install --id Cloudflare.cloudflared -e --source winget" -ForegroundColor Yellow
        exit 1
    }

    $OldCf = Get-Process -Name "cloudflared" -ErrorAction SilentlyContinue
    if ($OldCf) {
        Write-Host "[..] Stopping previous cloudflared instance..." -ForegroundColor Yellow
        $OldCf | Stop-Process -Force
        Start-Sleep -Seconds 1
    }

    if (Test-Path $LogFile) { Remove-Item $LogFile -Force -ErrorAction SilentlyContinue }
    Write-Host "[..] Starting Cloudflare Tunnel..." -ForegroundColor Yellow
    Start-Process -FilePath $CloudflaredExe -ArgumentList "tunnel", "--url", "http://127.0.0.1:$Port", "--logfile", $LogFile -WindowStyle Hidden | Out-Null

    for ($i = 0; $i -lt 50; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Path $LogFile) {
            $content = Get-Content $LogFile -Raw -ErrorAction SilentlyContinue
            if ($content -match "https://[a-z0-9\-]+\.trycloudflare\.com") {
                $TunnelUrl = $matches[0]
                break
            }
        }
    }

    if (-not $TunnelUrl) {
        Write-Host "[ERROR] Could not capture Cloudflare Tunnel URL. See: $LogFile" -ForegroundColor Red
        exit 1
    }
}

$EndpointUrl = "$TunnelUrl/alexa"
[System.IO.File]::WriteAllText($UrlFile, $EndpointUrl, $Utf8NoBom)
try { Set-Clipboard -Value $EndpointUrl } catch { }
Write-Host "[OK] Endpoint URL ($TunnelProvider): $EndpointUrl (copied to clipboard)" -ForegroundColor Green

# 3. Update Alexa Skill manifest automatically via ASK CLI when available
$env:NODE_OPTIONS = "--use-system-ca"
$AskCmd = Get-Command ask -ErrorAction SilentlyContinue
if ($AskCmd -and $SkillId) {
    Write-Host "[..] Updating Alexa Skill endpoint via ASK CLI..." -ForegroundColor Yellow
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $rawManifest = (& ask smapi get-skill-manifest -s $SkillId -g development 2>$null) -join "`n"
        if ($LASTEXITCODE -ne 0 -or -not $rawManifest.Trim()) { throw "Failed to fetch skill manifest" }

        $manifestObj = $rawManifest | ConvertFrom-Json
        if (-not $manifestObj.manifest.apis.custom.endpoint) {
            $manifestObj.manifest.apis.custom | Add-Member -NotePropertyName "endpoint" -NotePropertyValue ([pscustomobject]@{})
        }
        $manifestObj.manifest.apis.custom.endpoint.uri = $EndpointUrl
        $manifestObj.manifest.apis.custom.endpoint.sslCertificateType = $CertType

        $tmpManifest = Join-Path $BridgeDir "manifest.tmp.json"
        $payload = $manifestObj | ConvertTo-Json -Depth 20
        [System.IO.File]::WriteAllText($tmpManifest, $payload, $Utf8NoBom)

        $updOut = (& ask smapi update-skill-manifest -s $SkillId -g development --manifest "file:$tmpManifest" 2>&1) -join "`n"
        $updExit = $LASTEXITCODE
        Remove-Item $tmpManifest -Force -ErrorAction SilentlyContinue
        if ($updExit -ne 0) { throw $updOut }

        Write-Host "[OK] Amazon Alexa endpoint updated automatically ($CertType)." -ForegroundColor Green
    } catch {
        Write-Host "[WARN] ASK CLI endpoint update failed: $($_.Exception.Message)" -ForegroundColor Yellow
        $EndpointPage = "https://developer.amazon.com/alexa/console/ask/build/custom/$SkillId/development/$ConsoleLocale/endpoint"
        Write-Host "Open endpoint page (URL is in clipboard): $EndpointPage" -ForegroundColor Cyan
        Start-Process $EndpointPage
    } finally {
        $ErrorActionPreference = $prevEap
    }
} else {
    Write-Host "[INFO] ASK CLI not configured or ALEXA_SKILL_ID empty." -ForegroundColor Yellow
    if ($SkillId) {
        $EndpointPage = "https://developer.amazon.com/alexa/console/ask/build/custom/$SkillId/development/$ConsoleLocale/endpoint"
        Write-Host "Opening endpoint page — paste (Ctrl+V) and click Save: $EndpointPage" -ForegroundColor Cyan
        Start-Process $EndpointPage
    }
    Write-Host "To automate endpoint updates, run once:" -ForegroundColor Gray
    Write-Host "  `$env:NODE_OPTIONS='--use-system-ca'; npm install -g ask-cli; ask configure" -ForegroundColor Gray
}

Write-Host ""
Write-Host "Alexa Agent Bridge is ready." -ForegroundColor Green
