# Changelog

All notable architectural changes to **Alexa Agent Bridge** are documented here, including **why** we changed each component and **what** replaced it.

## 2026-12-30 — Local Unlimited TTS + Tailscale Funnel + Expanded Auto-Heal

### Why we changed
1. **Voice Monkey monthly quota exhaustion (`HTTP 429 MONTHLY_QUOTA_EXCEEDED`):** High-frequency completion announcements across multiple agents burned through Voice Monkey's monthly free quota within days, silencing Echo notifications for weeks.
2. **Cloudflare Quick Tunnel DNS outages (`NXDOMAIN` / `DOH_STATUS=3`):** `*.trycloudflare.com` quick tunnels have no uptime SLA and repeatedly failed DNS publication even when `cloudflared` was connected (`REGISTERED=True`), breaking inbound Alexa voice commands (*"There was a problem with the requested skill's response"*).
3. **False-positive deduplication & restart friction:** `already_notified_in_turn` skipped turns when code edits simply mentioned `send-alexa.js`, and Antigravity restarts rotate `ANTIGRAVITY_LS_ADDRESS` / `ANTIGRAVITY_CSRF_TOKEN`.

### What's new
- **Local unlimited Echo TTS (`alexa-remote2` daemon — `be08d72`):**
  - Added `scripts/alexa-remote-daemon.js` running locally on `127.0.0.1:8788` with zero monthly quota and native Alexa speech (`speak` or `announcement`).
  - Installed in an **isolated user directory** (`%USERPROFILE%\.alexa-agent-bridge\local-tts`) so the git repo stays **zero-dependency** and plugin updates never wipe your cookie.
  - One-time browser sign-in via `bridge/scripts/LoginAlexaLocal.bat` (`login-alexa-local.ps1`); passwords are never stored, and cookies auto-refresh every 4 days.
  - Unified `TTS_PROVIDER=auto|alexa_remote|voicemonkey|windows_tts` routing in `scripts/alexa-lib.js`, `scripts/send-alexa.js`, `scripts/dsh-alexa-notifier.mjs`, and `bridge/server.py`, keeping Voice Monkey and offline Windows `System.Speech` as optional fallbacks.
- **Expanded auto-heal & browser-only re-login prompt (`63b2b41`):**
  - `watchdog.ps1` now monitors `127.0.0.1:8788/health`: restarts the hidden daemon if dead and calls `POST /reload` if `ready: false` while the cookie exists.
  - Both JS (`alexa-lib.js`) and Python (`server.py`) perform a one-shot `POST /reload` + single retry on transient `500`/`503` errors.
  - If Amazon ever revokes the session (`loginRequired`), the daemon **never attempts automated login** — it only opens the login page in the browser once (30-min cooldown latch) for the user to sign in.
  - Fixed proxy login language by passing `baseAmazonPage` and `amazonPageProxyLanguage` to `alexa-cookie2`.
- **Tailscale Funnel fixed HTTPS URL (`a13d934`):**
  - Added `TUNNEL_PROVIDER=tailscale` support in `bridge/scripts/start.ps1` and `bridge/scripts/watchdog.ps1` for a permanent `https://<machine>.<tailnet>.ts.net/alexa` endpoint with automatic Let's Encrypt TLS (`sslCertificateType: "Trusted"`) and native background persistence (`tailscale funnel --bg`).
  - `cloudflared` quick tunnels remain available as the default when `TUNNEL_PROVIDER=cloudflared`.
  - Fixed PowerShell treating ASK CLI's asynchronous stderr `[Warn]` notice as a fatal error.

### Earlier milestones in this release
- **Multi-agent completion hooks:**
  - DeepSeek Harness (`dsh`) Cordis plugin (`scripts/dsh-alexa-notifier.mjs`, `df94877`).
  - Claude Code `Stop` hook (`scripts/claude-alexa-hook.js`, `426f661`).
  - OpenAI Codex `notify` hook with `--chain` support (`scripts/codex-alexa-notifier.js`, `426f661`).
- **False-positive deduplication fix (`edc9e75`):** `isDirectNotifyCommand()` restricts `already_notified_in_turn` to actual `run_command` executions instead of substring matches in file edits/reads.
- **Antigravity endpoint refresh (`ec64e06`, `f1c9dbf`):** `server.py` reloads `ANTIGRAVITY_LS_ADDRESS`/`ANTIGRAVITY_CSRF_TOKEN` before dispatch; documented the honest limitation that Antigravity filters `ANTIGRAVITY_*` env vars from plugin MCP servers (and may not pass them to hooks before interaction).
