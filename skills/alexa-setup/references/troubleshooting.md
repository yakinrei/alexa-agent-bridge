# Troubleshooting — Alexa Agent Bridge

| Symptom | Likely Cause | Fix |
|---|---|---|
| *"There was a problem with the requested skill's response"* + `502 Bad Gateway` | `server.py` is stopped or crashed | Run `bridge\scripts\Start.bat` or `AutoHeal.bat`; check `bridge\server.log`. |
| `HTTP 530` / DNS error on tunnel URL | Cloudflare quick tunnel restarted and URL changed | Run `bridge\scripts\start.ps1` (updates Amazon endpoint via ASK CLI automatically). |
| `EXCEEDED_MAX_REPROMPTS` in `server.log` | Reply didn't match a carrier phrase or `PROJECT_NAME` slot | Use the 2-step flow (*"open protocol"* → project name → order) or regenerate model with `build_model.py --discover`. |
| Echo says *"no text in announcement"* or stays silent | Voice Monkey v3 Alexa Routine is missing or `From` Echo isn't selected | Follow `references/voice-monkey.md` to create and save the `VM Speakers` routine. |
| `Voice Monkey HTTP 401` | Wrong token or API v2/v3 mismatch | v3 uses `Authorization: Bearer <token>` and `speech` field; verify `VOICEMONKEY_API_VERSION`. |
| *"must include a carrier phrase"* during model build | Bare `{command}` sample with `AMAZON.SearchQuery` | Use `bridge\tools\build_model.py` — every `SearchQuery` sample includes a carrier phrase. |
| `UNABLE_TO_VERIFY_LEAF_SIGNATURE` in `npm` / `ask` | Corporate/local proxy or Windows CA store not trusted by Node | Prefix commands with `$env:NODE_OPTIONS='--use-system-ca'`. |
| Antigravity returns connection refused / HTTP 401 after restart | `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` rotate on restart; if you call Alexa *before* opening a chat or sending a message in Antigravity, neither `SessionStart` nor `Stop` has fired yet to sync them | Open or complete any interaction in Antigravity (auto-syncs `bridge/.env` via hooks) or run `bridge\scripts\start.ps1` from inside Antigravity. |
| Antigravity project discovery returns empty list | Internal `conversation_summaries.db` schema changed or file missing | Check `discovery_warning` in `/health`; define explicit aliases in `bridge\config.json`. |
| Duplicate announcement on Echo for Alexa-started chats | Old standalone `alexa-protocol-notifier` plugin is still enabled | Disable/uninstall the old plugin on its customization page and keep `skipBridgeConversations: true`. |
