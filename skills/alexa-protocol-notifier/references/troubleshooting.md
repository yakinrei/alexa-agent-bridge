# Troubleshooting — Alexa Protocol Notifier

## 1. Check notifier logs

```powershell
node (Join-Path $env:USERPROFILE ".gemini\config\plugins\alexa-agent-bridge\scripts\send-alexa.js") --logs 30
```

Common `Stop hook skipped` reasons:
- `disabled`: `enabled` is `false` in `config.json` (run `--enable`).
- `not_fully_idle`: background tasks are still running; announcement fires once idle.
- `subagent` / `sidecar`: skipped to avoid duplicate parallel announcements.
- `originated_from_bridge`: the conversation started from Alexa, so the bridge handles announcing its completion.
- `no_execution_tools`: plain chat turn without tool execution (use `--mode always` to announce all replies).
- `clarifying_question_only`: agent only read files and ended with a question.
- `already_notified_in_turn` / `already_notified_step`: already announced for this turn.
- `quiet_hours`: currently inside the `quietHours` window in `config.json`.
- `termination_USER_CANCELED`: turn was cancelled by the user.

## 2. Dry-run the `Stop` hook locally

```powershell
$hook = Join-Path $env:USERPROFILE ".gemini\config\plugins\alexa-agent-bridge\scripts\stop-alexa-hook.js"
$payload = @{
  conversationId = "manual-test"
  terminationReason = "NO_TOOL_CALL"
  fullyIdle = $true
  cwd = (Get-Location).Path
  workspacePaths = @((Get-Location).Path)
  transcriptPath = "<PATH_TO_transcript.jsonl>"
} | ConvertTo-Json -Compress

$payload | node $hook --dry-run
```

## 3. Quiet hours

Edit `config.json` at the plugin root:

```json
"quietHours": {
  "enabled": true,
  "start": "23:00",
  "end": "07:00"
}
```
