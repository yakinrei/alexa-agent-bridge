# Alexa Agent Bridge

[Português (BR)](README.pt-BR.md) · [Changelog](CHANGELOG.md)

Two-way voice bridge connecting **Amazon Alexa** to multiple AI coding agents, bundled as a single **Antigravity plugin** with **unlimited local Echo announcements**, **fixed HTTPS tunnel support (Tailscale Funnel)**, and **13 official Alexa locales**.

## Supported Agents

| Backend (`BACKEND=`) | Greek prefix | How it runs | Completion notifier |
|---|---|---|---|
| `antigravity` *(default)* | **Alpha** | Local `ConversationService` HTTP API + `/notify` | Antigravity `Stop` hook (`stop-alexa-hook.js`) |
| `dsh` ([DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)) | **Delta** | `dsh --profile headless "<order>"` | Cordis `agent/turn-stopping` plugin (`dsh-alexa-notifier.mjs`) |
| `claude` (Claude Code CLI) | **Gamma** | `claude -p "<order>"` | Claude Code `Stop` hook (`claude-alexa-hook.js`) |
| `codex` (OpenAI Codex CLI / Desktop) | **Omega** | `codex exec "<order>"` | Codex `notify` hook with `--chain` (`codex-alexa-notifier.js`) |

> **Why not Freebuff or regular web/desktop chats?** Freebuff has no headless/non-interactive CLI flag, and regular Claude/ChatGPT chat apps do not expose local conversation APIs or hooks.
>
> **New to CLIs?** Follow [backends-setup.md](skills/alexa-setup/references/backends-setup.md) for beginner step-by-step setup.

## Why We Switched Architecture (v1.1)

See [CHANGELOG.md](CHANGELOG.md) for full details:
- **Outbound Echo TTS — from Voice Monkey → local `alexa-remote2` daemon (`127.0.0.1:8788`):**
  Voice Monkey's monthly free quota (`HTTP 429 MONTHLY_QUOTA_EXCEEDED`) runs out quickly when multiple agents send completion summaries. The local `alexa-remote2` daemon speaks directly through Amazon's web API using native Alexa voice (`speak` or `announcement`), with **zero monthly quota** and lower latency. Voice Monkey and offline Windows `System.Speech` remain optional fallbacks (`TTS_PROVIDER=auto`).
- **Inbound HTTPS Tunnel — from Cloudflare Quick Tunnels → Tailscale Funnel (`TUNNEL_PROVIDER=tailscale`):**
  Free `*.trycloudflare.com` quick tunnels have no uptime SLA and can intermittently return DNS `NXDOMAIN` (`Status=3`) even while connected. **Tailscale Funnel** gives you a free, **permanent fixed URL** (`https://<machine>.<tailnet>.ts.net/alexa`), auto-renewing Let's Encrypt TLS (`sslCertificateType: "Trusted"`), and native background persistence (`--bg`). Cloudflare quick tunnels stay supported as the default fallback.

## Features

- **Natural 2-step & 1-shot voice flow:**
  - *"Alexa, open protocol"* → *"Which protocol?"* → *"`<project>`"* → *"What do you need?"* → *"`<order>`"* → *"Starting protocol `<project>`."*
  - **Greek-letter agent switching:** say `"delta arena"` or `"arena delta"` to route directly to another agent while several run side by side (**Alpha**, **Delta**, **Gamma**, **Omega**).
  - Unknown projects ask *"Unknown protocol. Should I create it?"*
- **13 official Alexa locales** (9 base files in `bridge/locales/`):
  `pt-BR`, `en-US`, `en-GB`, `es-ES`, `es-MX`, `es-US`, `fr-FR`, `fr-CA`, `de-DE`, `it-IT`, `nl-NL`, `ja-JP` (space-free prefix matching), and `hi-IN`.
  *(Alexa Skills Kit does not offer Chinese or `pt-PT`; users in Portugal should use `pt-BR`.)*
- **Unified unlimited notifier (no duplicate announcements):**
  - Shared `config.json` controls pause (`enabled`), `quietHours`, and spoken `projectAliases` across all agents.
  - Runs started via Alexa set `ALEXA_BRIDGE_ORIGIN=1` (or `[Origin: Alexa | ...]`) so completion hooks never double-announce.
  - Optional `alexa-remote2` runtime + Amazon cookie live **outside the repo** in `%USERPROFILE%\.alexa-agent-bridge\local-tts` — keeping this repository **zero-dependency**.
- **Real-time orchestration core (v1.3–v1.6.1 — decoupled from Alexa):**
  - Persistent **SQLite task ledger** (`bridge/task_store.py`, WAL mode) with sequential IDs (`#1, #2...`), durable statuses (`queued` / `running` / `done` / `failed` / `cancelled`), 7-day default timeout (`604800s`) with 15s heartbeat, PID reconciliation + recoverable `queued` tasks on restart, single-instance lock (`bridge/instance_lock.py`), and structured error classification.
  - **Permission profiles & manual approval:** `trusted` (default), `restricted`, and `manual_approval` (`permissionProfile` on `POST /tasks`, gated until `POST /tasks/<id>/approve` or the **Approve** button in `/ui`).
  - **Concurrency limiter (`TaskScheduler`):** `MAX_CONCURRENT_TASKS` global limit (default `2`) + max **1 active task per project** (second order stays `queued` and starts automatically).
  - **Voice status & cancel intents** in all 13 locales (`StatusIntent`, `CancelTaskIntent`): *"status"*, *"status of project Arena"*, *"status of task 6"*, *"cancel project Arena"*, *"cancel task 6"*, plus `"Task N."` spoken when a task starts.
  - **Real-time monitoring UI** at `http://127.0.0.1:8787/ui` (13-locale language switcher, **Log** viewer modal with Copy button, **Retry** / **Approve** buttons, bottom **Clear** button that resets IDs to `#1` when no tasks remain, and optional **Sandbox: Host / Docker** toggle) powered by **Server-Sent Events (`GET /events`)** + local REST API (`GET/POST /tasks`, `POST /tasks/clear`, `POST /tasks/<id>/retry`, `POST /tasks/<id>/approve`, `GET/POST /settings`, `GET /tasks/<id>`, `POST /tasks/<id>/cancel`) — all blocked externally through proxies without `NOTIFY_SECRET`. Public `GET /health` returns only `{"ok": true}`.
  - **Real process-tree cancellation** via `subprocess.Popen` (`taskkill /T /F` on Windows, process-group kill on POSIX) and **optional Docker sandbox** (`SANDBOX_MODE=host|docker` in `bridge/sandbox.py` + non-root `USER node` `bridge/Dockerfile.sandbox` template): default `host` mode confines `cwd` and scrubs bridge secrets (zero Docker needed); optional `docker` mode adds `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--read-only`, `--tmpfs /tmp`, CPU/RAM/PID caps, and non-root UID/GID support.
  - **Formal `TTSProvider` interface (`bridge/tts.py`)** decoupling `alexa_remote`, `voicemonkey`, and `windows_tts` from the orchestration core.
- **Two-layer invisible auto-heal (no flashing windows):**
  - `server.py` (`AUTO_HEAL_ON_ERROR=true`): reloads `.env`/projects once and retries failed tasks once.
  - Local TTS daemon auto-heal (`alexa-lib.js`, `server.py`, `watchdog.ps1`): restarts the hidden `8788` daemon if stopped, calls `POST /reload` once and retries transient `500`/`503` errors, refreshes cookies automatically every 4 days, and if Amazon ever revokes the session, **only opens the login page in the browser once** (30-min cooldown) for the user to sign in manually.
  - Background watchdog (`AutoHeal.bat` / `watchdog.ps1`): checks `server.py`, local TTS daemon, active tunnel (`tailscale` or `cloudflared`), and public URL every **120s** completely hidden (`-WindowStyle Hidden`). Use `Stop.bat` to stop everything cleanly.

## Quick Start (Windows PowerShell 5.1)

1. Install this plugin into `%USERPROFILE%\.gemini\config\plugins\alexa-agent-bridge`.
2. Run `/alexa-setup` in Antigravity — or manually:
   - Copy `config.example.json` → `config.json`, `bridge/.env.example` → `bridge/.env`, `bridge/config.example.json` → `bridge/config.json`.
   - Set `BACKEND`, `BRIDGE_LOCALE`, and `PROJECTS_BASE_DIR` (required for `dsh`/`claude`/`codex`).
   - *(Recommended — unlimited Echo TTS)* Run `bridge\scripts\LoginAlexaLocal.bat` once to install `alexa-remote2` outside the repo and sign in to Amazon in your browser (`TTS_PROVIDER=auto`).
   - *(Recommended — fixed HTTPS URL)* Install Tailscale (`winget install --id Tailscale.Tailscale -e --source winget`), run `tailscale up` and `tailscale funnel --bg --https=443 http://127.0.0.1:8787`, and set `TUNNEL_PROVIDER=tailscale` in `bridge/.env`.
   - Generate the interaction model with your real projects: `py -3 bridge\tools\build_model.py --locale en-US --discover`.
   - Authenticate ASK CLI (`$env:NODE_OPTIONS='--use-system-ca'; ask configure`) and run `bridge\scripts\Start.bat` (or `AutoHeal.bat`).

## Notes & Limitations

- **Windows + macOS/Linux launchers:** PowerShell 5.1 scripts (`bridge\scripts\Start.bat` / `AutoHeal.bat` / `Stop.bat`) for Windows, plus a lightweight POSIX launcher (`bridge/scripts/start.sh`) for macOS and Linux.
- **Tailscale Funnel vs. LAN-only:** Alexa Custom Skills require a public HTTPS endpoint (port `443`) called by Amazon's cloud servers. Tailscale Funnel provides a free fixed `*.ts.net` URL with fair-use bandwidth limits (non-commercial Personal plan) — plenty for ~1–3 KB JSON voice webhooks. Outbound completion announcements via `alexa-remote2` need no tunnel at all.
- **Antigravity restart (port/token sync limitation):** `SessionStart` and `Stop` hooks are wired to sync `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` into `bridge/.env` (and `server.py` reloads them before dispatch). However, Antigravity strips `ANTIGRAVITY_*` env vars from plugin MCP servers and may not expose them to hooks before interaction. If Antigravity restarts and voice orders return connection refused, run `bridge\scripts\start.ps1` from inside Antigravity.
- **Best-effort Antigravity discovery:** `antigravity` reads `~/.gemini/antigravity/conversation_summaries.db` read-only. If a future schema change breaks discovery, it falls back to `bridge/config.json` aliases and reports `discovery_warning` in `/health`.
- **Migrating from standalone `alexa-protocol-notifier`:** disable or uninstall the old plugin after enabling `alexa-agent-bridge` to avoid duplicate announcements.
- **Security (v1.2 — fail-closed by default):**
  - Cryptographic verification of inbound `/alexa` requests via [bridge/alexa_security.py](bridge/alexa_security.py): strict `SignatureCertChainUrl` SSRF checks (`https`, `s3.amazonaws.com`, port `443`, normalized `/echo.api/` path, no redirects), X.509 chain & root CA trust validation, `echo-api.amazon.com` SAN check, `Signature-256` (RSA-SHA256) / legacy `Signature` (RSA-SHA1) verification over raw POST bytes, ±150s `request.timestamp` replay protection, **plus persistent `requestId` idempotency** in SQLite (`consumed_requests`) to block intra-window replays (`pip install -r bridge/requirements-security.txt`).
  - Constant-time `ALEXA_SKILL_ID` enforcement (`hmac.compare_digest`), **fail-closed by default** (`REQUIRE_ALEXA_SKILL_ID=true` returns `HTTP 403` when empty).
  - Reverse-proxy loopback hardening on `/notify` and `/test-voice`: requests carrying forwarding headers (`X-Forwarded-For`, `Tailscale-Funnel-Request`, `CF-Connecting-IP`, etc.) are rejected unless authenticated with `NOTIFY_SECRET`.
  - Never commit `.env`, `config.json`, `alexa-cookie.json`, logs, or state files.

## Tests

```powershell
py -3 -m unittest discover -s bridge\tests -v
```

## License

[MIT](LICENSE) — © 2026 [yakinrei](https://github.com/yakinrei)
