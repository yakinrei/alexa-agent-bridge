# Alexa Agent Bridge

[Português (BR)](README.pt-BR.md)

Two-way voice bridge connecting **Amazon Alexa** (via **Voice Monkey v3**) to multiple AI coding agents, bundled as a single **Antigravity plugin** with automatic completion announcements and **13 official Alexa locales**.

## Supported Agents

| Backend (`BACKEND=`) | How it runs | Project discovery |
|---|---|---|
| `antigravity` *(default)* | Local `ConversationService` HTTP API + `/notify` | Auto-discovered (best-effort) from `conversation_summaries.db` + `bridge/config.json` |
| `dsh` ([DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)) | `dsh --profile headless "<order>"` | Subfolders of `PROJECTS_BASE_DIR` + `bridge/config.json` |
| `claude` (Claude Code CLI) | `claude -p "<order>"` | Subfolders of `PROJECTS_BASE_DIR` + `bridge/config.json` |
| `codex` (OpenAI Codex CLI) | `codex exec "<order>"` | Subfolders of `PROJECTS_BASE_DIR` + `bridge/config.json` |

> **Why not Freebuff or GUI desktop chats?** Freebuff currently has no headless/non-interactive CLI flag (stdin waits for a TTY), and Claude/ChatGPT desktop chat apps do not expose a local conversation API like Antigravity.
>
> **New to CLIs?** Follow the beginner step-by-step guide in [backends-setup.md](skills/alexa-setup/references/backends-setup.md) to install and sign in to `antigravity`, `claude`, `codex`, or `dsh`.

## Features

- **Natural 2-step & 1-shot voice flow:**
  - *"Alexa, open protocol"* → *"Which protocol?"* → *"`<project>`"* → *"What do you need?"* → *"`<order>`"* → *"Starting protocol `<project>`."*
  - **Greek-letter agent switching** when multiple agents run side-by-side (say the prefix before the project or with a preposition, e.g. `"delta arena"`, `"arena on gamma"`): **Alpha** (`antigravity`), **Delta** (`dsh` / DeepSeek Harness), **Gamma** (`claude`), **Omega** (`codex`). Omitting it uses your default `BACKEND`.
  - Unknown projects ask *"Unknown protocol. Should I create it?"* — say *"yes"* to create the folder (if `PROJECTS_BASE_DIR` is set) and kick off the task.
- **13 official Alexa locales** (9 base language files in `bridge/locales/`):
  `pt-BR`, `en-US`, `en-GB`, `es-ES`, `es-MX`, `es-US`, `fr-FR`, `fr-CA`, `de-DE`, `it-IT`, `nl-NL`, `ja-JP` (space-free prefix matching), and `hi-IN`.
  *(Alexa Skills Kit does not offer Chinese or `pt-PT`; users in Portugal should use `pt-BR`.)*
- **Unified notifier (`alexa-protocol-notifier` merged in):**
  - Antigravity `Stop` hook announces completed tasks automatically without extra LLM calls.
  - Shared `config.json` controls pause (`enabled`), `quietHours`, and spoken `projectAliases` for both directions.
  - Conversations started via Alexa are skipped by the `Stop` hook (`skipBridgeConversations: true`) so you never hear duplicate announcements.
- **Zero external dependencies:** Python 3.10+ stdlib for `bridge/`, Node.js 22+ stdlib for `scripts/`.
- **Two-layer auto-heal (invisible, no flashing windows):**
  - On-demand inside `server.py` (`AUTO_HEAL_ON_ERROR=true`): if a task fails (e.g., rotated Antigravity token), it reloads `.env` and project discovery **once** and retries the command **once**.
  - Optional background watchdog (`AutoHeal.bat` / `watchdog.ps1`): checks `server.py`, `cloudflared`, and the public URL every **120s** (configurable via `-IntervalSeconds`, or single check with `-Once`) and runs completely hidden (`-WindowStyle Hidden`). Use `Stop.bat` to shut everything down cleanly.
- **Guided setup skill (`/alexa-setup`):** walks through prerequisites, Voice Monkey, ASK CLI skill creation (no Developer Console clicking), and verification.

## Quick Start (Windows PowerShell 5.1)

1. Install this plugin into `%USERPROFILE%\.gemini\config\plugins\alexa-agent-bridge` (or clone inside a workspace and run setup).
2. Run `/alexa-setup` inside Antigravity — or manually:
   - Copy `config.example.json` → `config.json`, `bridge/.env.example` → `bridge/.env`, `bridge/config.example.json` → `bridge/config.json`.
   - Set `BACKEND`, `BRIDGE_LOCALE`, `VOICEMONKEY_TOKEN`, `VOICEMONKEY_DEVICE`, and backend-specific settings (`PROJECTS_BASE_DIR` for CLI backends).
   - Run `py -3 bridge\tools\build_model.py --locale en-US --discover` (replace with your locale).
   - Create your skill with ASK CLI (`$env:NODE_OPTIONS='--use-system-ca'; ask configure`) and double-click `bridge\scripts\Start.bat` (or `AutoHeal.bat`).

## Notes & Limitations

- **Windows v1:** PowerShell 5.1 scripts are included for Windows; macOS/Linux scripts are planned for v2.
- **Antigravity restart (port/token sync limitation):** `SessionStart` and `Stop` hooks automatically sync `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` into `bridge/.env` whenever Antigravity restarts on a new port/token (and `server.py` reloads them before dispatch). However, **if Antigravity restarts and you invoke Alexa *before* opening a chat or sending any message in Antigravity**, neither hook has fired yet — so the bridge will still hold the old port/token until you start or finish any interaction in Antigravity (or run `bridge\scripts\start.ps1` from inside Antigravity).
- **Best-effort Antigravity discovery:** `antigravity` reads `~/.gemini/antigravity/conversation_summaries.db` read-only. Because that is an internal, undocumented file, if a future Antigravity update changes its schema the bridge falls back to `bridge/config.json` aliases and reports `discovery_warning` in `/health`.
- **Migrating from standalone `alexa-protocol-notifier`:** disable or uninstall the old standalone plugin after enabling `alexa-agent-bridge` to avoid duplicate announcements.
- **Security:** `ALEXA_SKILL_ID` validation is enforced on `/alexa` when set, and `/notify` only accepts loopback requests (or matching `NOTIFY_SECRET`). Alexa request signature verification is planned for v2. Never commit `.env`, `config.json`, logs, or state files.

## Tests

```powershell
py -3 -m unittest discover -s bridge\tests -v
```

## License

[MIT](LICENSE) — © 2026 [yakinrei](https://github.com/yakinrei)
