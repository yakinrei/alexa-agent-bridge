---
name: alexa-setup
description: >-
  Guided interactive setup wizard for Alexa Agent Bridge on Windows PowerShell 5.1.
  Use when the user asks to configure, install, reconnect, or troubleshoot the
  Alexa voice bridge for Antigravity, DeepSeek Harness (dsh), Claude Code, or
  OpenAI Codex CLI.
---

# Alexa Agent Bridge Setup (`/alexa-setup`)

Walk the user step-by-step through configuring the plugin on **Windows PowerShell 5.1**. Always write `.env` and JSON files in **UTF-8 without BOM** and never ask the user to paste secret tokens into chat.

## Step 1 — Check prerequisites

Run:

```powershell
py -0 2>&1; where.exe python 2>&1
node --version 2>&1
Get-Command cloudflared, ask, dsh, claude, codex -ErrorAction SilentlyContinue | Select-Object Name, Source
```

Install missing tools:
- **cloudflared:** `winget install --id Cloudflare.cloudflared -e --source winget`
- **ASK CLI:** `$env:NODE_OPTIONS='--use-system-ca'; npm install -g ask-cli`
- **Python 3.10+:** `winget install --id Python.Python.3.12 -e --source winget`

## Step 2 — Choose backend & locale

Ask the user:
1. **Backend (`BACKEND`):** `antigravity` (default), `dsh` (DeepSeek Harness), `claude` (Claude Code CLI), or `codex` (OpenAI Codex CLI). *(Note: Freebuff is not supported because it has no headless CLI mode.)*
2. **Alexa locale (`BRIDGE_LOCALE`):** one of `pt-BR`, `en-US`, `en-GB`, `es-ES`, `es-MX`, `es-US`, `fr-FR`, `fr-CA`, `de-DE`, `it-IT`, `nl-NL`, `ja-JP`, `hi-IN`. *(Chinese and `pt-PT` are not supported by Alexa Skills Kit; Portugal users should pick `pt-BR`.)*
3. **Projects base folder (`PROJECTS_BASE_DIR`):** required for `dsh`, `claude`, and `codex`; optional for `antigravity` (used by the voice `create` command).

## Step 3 — Initialize config files (UTF-8 without BOM)

```powershell
$root = "<PLUGIN_ROOT>"
if (-not (Test-Path "$root\config.json")) { Copy-Item "$root\config.example.json" "$root\config.json" }
if (-not (Test-Path "$root\bridge\.env")) { Copy-Item "$root\bridge\.env.example" "$root\bridge\.env" }
if (-not (Test-Path "$root\bridge\config.json")) { Copy-Item "$root\bridge\config.example.json" "$root\bridge\config.json" }
```

If `BACKEND=antigravity`, sync `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` from the active Antigravity session environment (never echo token values). If `BACKEND` is `dsh`, `claude`, or `codex`, follow the beginner step-by-step guide in [backends-setup.md](./references/backends-setup.md) to install, authenticate, and verify the CLI responds cleanly.

## Step 4 — Configure Voice Monkey

Guide the user using [voice-monkey.md](./references/voice-monkey.md):
1. Create an account at `https://voicemonkey.io` and enable the **Voice Monkey** Alexa skill on the same Amazon account as their Echo.
2. Create a **Speaker** device targeting their Echo and copy `VOICEMONKEY_TOKEN` and `VOICEMONKEY_DEVICE` into `bridge\.env` locally (do not paste in chat).
3. Create the Alexa app Routine for Voice Monkey v3 (`Smart Home -> Alexa Voice Monkey v3 -> VM Speakers -> <device>` → action `Skills -> Voice Monkey` → select Echo under `From` → Save).
4. Test locally once `server.py` is running:
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8787/test-voice -ContentType "application/json" -Body '{}'
   ```

## Step 5 — Create & deploy the Alexa Skill via ASK CLI (no Developer Console clicks)

1. Configure ASK CLI once (answer **No** when asked to link an AWS account — AWS Lambda is not used):
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; ask configure
   ```
2. Optionally regenerate the interaction model with the user's real discovered projects:
   ```powershell
   py -3 bridge\tools\build_model.py --locale <LOCALE> --discover
   ```
3. Create a minimal manifest JSON (`manifest.json`, UTF-8 without BOM) with `apis.custom.endpoint.uri` set to a placeholder `https://example.com/alexa` and `sslCertificateType: "Wildcard"`, then run:
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; ask smapi create-skill-for-vendor --manifest "file:bridge\manifest.tmp.json"
   ```
   Save the returned `skillId` to `ALEXA_SKILL_ID` in `bridge\.env`, delete `bridge\manifest.tmp.json`, and upload the model:
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; ask smapi set-interaction-model -s <SKILL_ID> -g development -l <LOCALE> --interaction-model "file:bridge\models\<LOCALE>.json"
   ```
   Poll build status until `SUCCEEDED`:
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; ask smapi get-skill-status --skill-id <SKILL_ID> --resource interactionModel
   ```

## Step 6 — Start bridge, tunnel, and auto-update Amazon endpoint

Run:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$root\bridge\scripts\start.ps1"
```

Verify:
- `Invoke-RestMethod http://127.0.0.1:8787/health` returns `ok: true` and `voicemonkey_configured: true`.
- Public URL from `bridge\last_tunnel_url.txt` (replace `/alexa` with `/health`) returns `ok: true`.
- `ask smapi get-skill-manifest -s <SKILL_ID> -g development` matches `bridge\last_tunnel_url.txt`.

## Step 7 — End-to-end verification & optional auto-heal

Test with ASK CLI simulation or directly on the Echo device:
- Say **"Alexa, open protocol"** (or localized invocation from `bridge/locales/<lang>.json`) → expect `"Which protocol?"`.
- Optional: put a shortcut to `bridge\scripts\AutoHeal.bat` in `shell:startup` so the watchdog restarts dropped tunnels and updates Amazon automatically.

If anything fails, check [troubleshooting.md](./references/troubleshooting.md).
