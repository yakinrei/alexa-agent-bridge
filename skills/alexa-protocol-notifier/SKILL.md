---
name: alexa-protocol-notifier
description: >-
  Manage and send Alexa voice announcements via Voice Monkey when Antigravity
  finishes a task (e.g. "Protocol <project> complete. <summary>"). Use when the
  user asks to test Alexa announcements, send a manual voice summary, pause or
  resume automatic notifications, toggle trigger mode (execution vs always), set
  spoken project aliases, configure quiet hours, or inspect notifier logs.
---

# Alexa Protocol Notifier

Automatically announces task completion on Amazon Echo devices via **Voice Monkey API v3** using the Antigravity `Stop` lifecycle hook (`hooks.json` -> `scripts/stop-alexa-hook.js`).

## How it works

- **Zero extra LLM calls:** the `Stop` hook runs locally in Node.js 22+ (zero external dependencies) and dispatches the HTTP call detached so it never blocks the UI.
- **Smart filter (`execution` mode by default):** announces turns with substantive work (file edits, commands, subagents, MCP, or 2+ reads/searches) and skips casual chat, subagents, sidecars, and manually cancelled turns.
- **No duplicate announcements:** conversations originated by the Alexa webhook bridge carry `[Origin: Alexa | ...]` and are skipped by the `Stop` hook (only the bridge announces them). Shared `config.json` controls `enabled`, `quietHours`, and `projectAliases` for both directions.
- **Credentials:** reads `VOICEMONKEY_TOKEN`, `VOICEMONKEY_DEVICE`, and `VOICEMONKEY_API_VERSION` from environment variables, plugin `.env`, or `bridge/.env`.

## Quick commands (Windows PowerShell 5.1)

```powershell
$cli = Join-Path $env:USERPROFILE ".gemini\config\plugins\alexa-agent-bridge\scripts\send-alexa.js"

# Status & recent logs
node $cli --status

# Dry-run without speaking on Echo
node $cli --project "My App" --summary "Build passed and tests are green." --dry-run

# Live voice test
node $cli --project "My App" --summary "Alexa Agent Bridge is connected."

# Pause / resume automatic announcements
node $cli --disable
node $cli --enable

# Trigger mode: execution-only (default) or every reply
node $cli --mode execution
node $cli --mode always

# Add a spoken pronunciation alias for a project folder
node $cli --alias "MY_APP=My App"

# Inspect last 30 log entries
node $cli --logs 30
```

## Manual announcements

```powershell
node (Join-Path $env:USERPROFILE ".gemini\config\plugins\alexa-agent-bridge\scripts\send-alexa.js") --project "<project-name>" --summary "<1-2-short-plain-sentences>"
```

Keep `<summary>` concise (up to ~240 characters), plain text, without markdown, URLs, or full file paths.

## Troubleshooting

See [troubleshooting.md](./references/troubleshooting.md) for common skip reasons, `Stop` hook simulation, and quiet hours configuration.
