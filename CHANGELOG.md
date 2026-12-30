# Changelog

All notable architectural changes to **Alexa Agent Bridge** are documented here, including **why** we changed each component and **what** replaced it.

## 2026-12-30 — v1.7.3 Profile Consistency, Crash Recovery & Traceback Redaction (Round 7 Fixes)

### P1 Fixes
- **Unified `_start_create()` with `ALEXA_DEFAULT_PERMISSION_PROFILE`:** Alexa project creation now inherits and enforces the configured default profile (`restricted` or `manual_approval`) just like `_start_task()`, holding `manual_approval` creations in `queued / awaiting_approval` and dispatching `dispatch_create_project()` upon approval.
- **In-flight Alexa `requestId` recovery via `get_request_record()`:** when a retried request finds `status='processing'` with an already-attached `task_id`, the handler synthesizes and caches the `200` status response for that task instead of rejecting with `400` or creating a duplicate.

### P2 Fixes
- **Traceback redaction (`_SecretRedactingFormatter`):** redacts the entire formatted log string — including `exc_info` tracebacks from `log.exception()` — across console and `server.log` handlers.
- **Validate retry target before claiming `Idempotency-Key`:** `POST /tasks/<id>/retry` now returns `404`/`409` *before* claiming the idempotency key so transient errors never leave the key stuck in `in_flight`.

## 2026-12-30 — v1.7.2 Legacy PID Safety, Log Redaction & Idempotency Links (Round 6 Fixes)

### Safety & Reliability
- **Never kill unverified legacy PIDs (`pid_started_at IS NULL`):** `reconcile_on_boot()` now terminates orphan PIDs *only* when a saved creation timestamp positively matches the live OS process; legacy rows with `pid_started_at=NULL` are marked `interrupted` without signaling the PID.
- **POSIX process-group guard:** `_terminate_orphan_pid()` only uses `os.killpg()` when the target process group differs from the bridge's own group; otherwise signals only the individual PID.
- **Global log redaction filter + JWT/PEM patterns:** `_SecretRedactingFilter` scrubs all emitted log lines (including `last_result.error` before persistence), and `redact_secrets()` now also catches JWTs and PEM private keys.
- **Task-linked idempotency & cached retry responses:** `consumed_requests` now includes `task_id` (linked on Alexa task creation for crash reconciliation), and `POST /tasks/<id>/retry` replays cached `200` JSON (`replayed: true`) for duplicate `Idempotency-Key` calls.
- **Configurable Alexa default profile (`ALEXA_DEFAULT_PERMISSION_PROFILE`):** allows operators to opt into `restricted` or `manual_approval` as the default for voice-originated orders.

## 2026-12-30 — v1.7.1 Threat-Model Hardening (Round 5 Fixes)

### P0 Fail-Closed Security Guards
- **Reject `restricted` on unisolated `host` mode & `antigravity` backend:** `POST /tasks`, `run_cli_command()`, and `AntigravityBackend.run_task()` now fail closed (`HTTP 400` / `SandboxViolationError`) when `permissionProfile='restricted'` is requested without Docker isolation or on the desktop Antigravity backend.
- **Strict environment allowlist for `restricted`:** `build_sanitized_env(restricted=True)` now builds the child environment strictly from `RESTRICTED_ENV_ALLOWLIST` *after* merging `extra_env`, preventing `GITHUB_TOKEN`, `AWS_SECRET_ACCESS_KEY`, `NPM_TOKEN`, `SSH_AUTH_SOCK`, etc. from leaking.
- **Opt-in `REQUIRE_NOTIFY_SECRET=true`:** disables loopback fallback on admin endpoints so compromised local agent processes cannot call `/settings`, `/tasks`, or `/approve` without `NOTIFY_SECRET`.

### P1 Recovery, Redaction & Idempotency
- **Active orphan termination on boot:** `reconcile_on_boot()` terminates surviving verified orphan PID trees (`taskkill /T /F` / `SIGKILL`) and removes matching named Docker containers (`aab-task-<id>`).
- **Cached Alexa `requestId` responses:** `consumed_requests` now stores `status` + `response_json` so legitimate retries of completed requests receive the cached `200` original JSON response instead of `400`.
- **Output secret redaction (`redact_secrets()`):** scrubs `sk-`, `ghp_`, `github_pat_`, `AKIA`, `xox*-`, and `Bearer` tokens from `restricted` task logs/summaries.

### UI Enhancement
- **Docker CPU & RAM controls bar (`bridge/ui/index.html`):** configurable `--cpus` and `--memory` (GB) bar shown when `Sandbox: Docker` is active (saved in `bridge/config.json`).

## 2026-12-30 — v1.7.0 Reliability & Security Hardening (Round 4 Fixes)

### P0 Security & Concurrency Fixes
- **Preserve `permissionProfile` on retry (`POST /tasks/<id>/retry`):** retrying a `manual_approval` or `restricted` task no longer silently downgrades it to `trusted`; `manual_approval` tasks return to `awaiting_approval` until approved again. Added optional `Idempotency-Key` deduplication on retries.
- **Atomic approval transition (`approve_task_atomic()`):** `POST /tasks/<id>/approve` now performs a single atomic `UPDATE ... WHERE status='queued' AND error_class='awaiting_approval'` and returns `409 Conflict` to losing concurrent callers. `TaskScheduler.submit()` also rejects duplicate `task_id` submissions.
- **Active enforcement of `restricted` permission profile:** `permissionProfile` now flows from `server.py` into all backends and `run_cli_command()`. `restricted` requires a validated non-empty `cwd`, strips provider API keys from child `env` by default, and enforces `--network=none` in Docker mode.

### P1 Process Recovery & Container Safety
- **PID creation timestamp + honest `orphaned` state (`bridge/task_store.py`):** stores `pid_started_at` (Windows `GetProcessTimes` / POSIX `/proc/<pid>/stat`) to prevent PID-reuse false positives. Surviving unattachable processes are marked `failed / orphaned` instead of remaining stuck in `running` forever.
- **Docker root UID 0 guard & mandatory Alexa `requestId`:** refuses explicit/auto `--user 0` in Docker unless `SANDBOX_ALLOW_ROOT=true`; rejects missing `request.requestId` with `HTTP 400` when `VERIFY_ALEXA_SIGNATURE=true`.

## 2026-12-30 — v1.6.1 Round 3 Security & Maintenance Hardening

### Security & Hardening
- **Minimal public `GET /health`:** proxied/unauthenticated requests now return only `{"ok": true}` (preventing public exposure of `projects_mapped`, `tasks_stats`, `backend`, or `sandbox_mode` over Tailscale Funnel). Full diagnostics remain available on loopback / `NOTIFY_SECRET`.
- **Non-root `USER node` in `bridge/Dockerfile.sandbox`:** ensures built sandbox containers never run as `root` even when `--user` is omitted.
- **Task permission profiles (`trusted`, `restricted`, `manual_approval`):** stored in SQLite (`permission_profile` with automatic `ALTER TABLE` migration). `manual_approval` tasks stay held in `queued` (`error_class='awaiting_approval'`) until approved via `POST /tasks/<id>/approve` (loopback/`NOTIFY_SECRET` only) or the **Approve** button in `/ui`.

### Architecture & Hygiene
- **Formal `TTSProvider` interface (`bridge/tts.py`):** extracted `AlexaRemoteTTSProvider`, `VoiceMonkeyTTSProvider`, and `WindowsTTSProvider` behind a common ABC.
- **Updated stale `server.py` header docstring** (local `alexa-remote2` instead of legacy Voice Monkey-only wording).
- **Automated version-sync & Round 3 test suite (`TestRound3Hardening`):** enforces matching versions across `plugin.json`, `server.py`, and `CHANGELOG.md`.

## 2026-12-30 — v1.6 Reliability, Modularity & Live Docker Verification

### Reliability & Safety
- **PID reconciliation on boot (`reconcile_on_boot()` in `bridge/task_store.py`):** checks whether recorded OS PIDs are still alive before marking leftover `running` tasks as `interrupted`.
- **Single-instance file lock (`bridge/instance_lock.py`):** OS-level non-blocking lock (`msvcrt` / `fcntl`) on `bridge/.server.lock` prevents two `server.py` processes from sharing the same `tasks.db`.
- **Manual task retry (`POST /tasks/<id>/retry` + Retry button in `/ui`):** one-click re-queueing of `failed` or `cancelled` tasks (blocked externally via proxy).
- **Smart retry policy (`NON_RETRYABLE_ERROR_CLASSES` in `bridge/server.py`):** skips auto-heal retries for deterministic failures (`sandbox`, `cancelled`, `config`) while keeping one-shot `.env` reload retries for `auth`/`network`/`timeout`/`agent_exit`.

### Architecture & Verification
- **Modularized `bridge/server.py`:** extracted outbound voice routing into `bridge/tts.py`, Alexa response/formatting helpers into `bridge/alexa_intents.py`, and single-instance locking into `bridge/instance_lock.py`.
- **Live hardened Docker verification:** verified `sandbox.wrap_command_for_docker()` against Docker Engine (`debian:bookworm-slim`) confirming writable `/workspace`, read-only rootfs, and scrubbed bridge secrets.

## 2026-12-30 — v1.5 Consolidation (Replay Idempotency, Hardened Docker, Adapter Contracts & Queue Recovery)

### Security & Isolation
- **Persistent Alexa `requestId` idempotency (`consumed_requests` in `bridge/task_store.py`):** blocks duplicate/replayed requests even *within* the ±150s `request.timestamp` window (`HTTP 400 Duplicate Alexa requestId`), with automatic TTL cleanup.
- **Hardened optional Docker sandbox (`bridge/sandbox.py`):** added `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--read-only`, `--tmpfs /tmp:rw,noexec,nosuid,size=256m`, and non-root `--user` support (`SANDBOX_DOCKER_USER`, automatic host UID:GID on POSIX). Added starter template `bridge/Dockerfile.sandbox`.

### Reliability & Contracts
- **Aligned `AgentBackend.run_task()` abstract signature (`bridge/backends/base.py`)** with all 4 concrete adapters (`on_start`, `should_cancel`, `on_heartbeat`) and added `TestV15ContractsAndReplay` contract tests verifying every adapter accepts the exact kwargs used by `server.py`.
- **Recoverable queued tasks on restart (`bridge/task_store.py`, `bridge/server.py`):** `mark_interrupted_on_boot()` now marks only leftover `running` tasks as `interrupted`, while `queued` tasks are preserved and re-submitted to `TaskScheduler` automatically on boot.
- **UI & Alexa NLU polish (carried from post-1.4 fixes):** added bottom **Clear** button (`POST /tasks/clear`, resets ID sequence to `#1` when empty), optional **Sandbox: Host / Docker** toggle (`GET/POST /settings`), and 2-step order rescue for `StatusIntent`/`CancelTaskIntent` plus tightened locale samples.

## 2026-12-30 — v1.4 Concurrency Limiter, Voice Status/Cancel, Per-Task Logs & CI

### Orchestration & Concurrency
- **Concurrency scheduler (`TaskScheduler` in `bridge/task_store.py`):** enforces `MAX_CONCURRENT_TASKS` globally (default `2`) and max **1 active task per project**; additional orders remain `queued` and start automatically when the previous task finishes or is cancelled.
- **Voice `StatusIntent` & `CancelTaskIntent` (all 13 Alexa locales):** ask *"status"*, *"status of Arena"*, *"status of task 6"*, *"cancel Arena"*, or *"cancel task 6"*. Starting speech now appends `"Task N."` (`task_id_suffix`) so you always have the numeric task ID.
- **Per-task execution logs (`output_log`):** CLI `stdout`/`stderr` tail (capped at 64 KB) is stored in SQLite (with automatic `ALTER TABLE` migration for v1.3 DBs), returned on `GET /tasks/<id>` (`include_log=True`), omitted from `GET /tasks` list (`hasLog: true/false`), and viewable in a localized dark monospace modal with a **Copy** button in `/ui`.

### Security & Quality
- **Strict `ALEXA_SKILL_ID` enforcement:** `REQUIRE_ALEXA_SKILL_ID` defaults to `VERIFY_ALEXA_SIGNATURE` (`true` in production), so an empty `ALEXA_SKILL_ID` fails closed (`HTTP 403`) instead of accepting any signed Alexa skill.
- **End-to-end integration tests & GitHub Actions CI (`.github/workflows/ci.yml`):** added `TestAlexaEndToEndAndConcurrency` covering the 2-step Alexa flow → SQLite → `StatusIntent` → `CancelTaskIntent` → log persistence, `TaskScheduler` serialization/cap, and strict `403` enforcement; matrix runs Python 3.12 + Node 22 checks (including inline UI `<script>` syntax) on Ubuntu, Windows, and macOS.
- **Default 7-day timeout (`604800s`):** raised `POLL_TIMEOUT_SECONDS` and `CLI_TIMEOUT_SECONDS` defaults to 1 week (zero LLM token / cloud cost from idle local polling/heartbeats).

## 2026-12-30 — v1.3 Real-Time Core (SQLite + SSE), Monitoring UI & Sandbox Guardrails

### Orchestration Core (decoupled from Alexa)
- **Persistent SQLite task ledger (`bridge/task_store.py`):** sequential numeric task IDs (`#1, #2, ...`), WAL mode, durable statuses (`queued`, `running`, `done`, `failed`, `cancelled`), 24h-ready heartbeat (`updated_at`), restart recovery (`mark_interrupted_on_boot()`), and structured error classification (`auth`, `timeout`, `network`, `config`, `sandbox`, `cancelled`, `interrupted`, `agent_exit`).
- **Real-time EventBus & SSE (`GET /events`):** thread-safe pub/sub streaming `task.created`, `task.updated`, `task.done`, `task.failed`, and `task.cancelled` live to subscribers with `: keepalive` heartbeats.
- **Alexa-independent REST API (loopback/`NOTIFY_SECRET` only):** `GET /tasks`, `GET /tasks/<id>`, `POST /tasks`, `POST /tasks/<id>/cancel` — all blocked from external Tailscale Funnel / Cloudflare proxies.
- **Real-time monitoring UI (`GET /ui`, `bridge/ui/index.html`):** self-contained dark-mode dashboard (zero external CDNs/build step) with live SSE status badge, KPI counters, filters, search, live elapsed timers, cancel buttons, and a "New Task" form.

### Execution & Sandbox Guardrails
- **Real process-tree cancellation (`bridge/backends/base.py`):** upgraded `run_cli_command()` from `subprocess.run()` to `subprocess.Popen()` with cooperative `should_cancel`, stored OS PID, 15s heartbeat callbacks, and `taskkill /T /F` (Windows) / process-group kill (POSIX) supporting up to 24h (`86400s`) runs.
- **Pragmatic CLI sandbox (`bridge/sandbox.py`):** working-directory confinement inside `PROJECTS_BASE_DIR` (blocking OS system dirs, filesystem roots, and sensitive home dirs like `~/.ssh`), plus bridge-secret env scrubbing (removes `VOICEMONKEY_TOKEN`, `NOTIFY_SECRET`, `ANTIGRAVITY_CSRF_TOKEN`, etc. while preserving agent provider keys). Clearly scoped as process/cwd guardrails rather than an OS VM/container.

## 2026-12-30 — v1.2 Security Hardening & macOS/Linux Launcher

### Security (P0)
- **Cryptographic Alexa request verification (`bridge/alexa_security.py`):**
  - Enforces strict `SignatureCertChainUrl` SSRF checks (`https`, `s3.amazonaws.com`, port `443`/default, normalized `/echo.api/` path, no credentials, no redirects, 64 KB cap).
  - Validates full X.509 certificate chain, validity window, `echo-api.amazon.com` SAN, and anchor trust against system root CAs using `cryptography` (`bridge/requirements-security.txt`).
  - Verifies `Signature-256` (RSA-SHA256) or legacy `Signature` (RSA-SHA1) over exact raw HTTP POST bytes.
  - Enforces ±150s `request.timestamp` replay window (returns HTTP `400` on invalid/missing signatures per Alexa certification spec; fails closed when `VERIFY_ALEXA_SIGNATURE=true`).
- **Reverse-proxy loopback bypass fix (`bridge/server.py`):**
  - Hardened `_is_loopback()` to reject requests carrying proxy forwarding headers (`X-Forwarded-For`, `Forwarded`, `X-Real-Ip`, `CF-Connecting-IP`, `Tailscale-Funnel-Request`, `Tailscale-User-Login`) so `/notify` and `/test-voice` cannot be reached externally through Tailscale Funnel or Cloudflare Tunnel when `NOTIFY_SECRET` is empty.
- **Security test suite (`TestAlexaSecurity`, 17/17 tests passing):** real RSA-2048 X.509 CA/leaf tests covering valid SHA-256 & SHA-1, tampered bodies, bad cert URLs, expired/future timestamps, wrong SAN, expired cert, untrusted roots, unsigned `/alexa` (400), and spoofed loopback `/notify` (403).

### Cross-platform & Maintenance
- Added lightweight POSIX launcher `bridge/scripts/start.sh` for macOS and Linux (supports `python3`, optional `alexa-remote-daemon.js`, and `tailscale` or `cloudflared`).
- Updated `plugin.json` to `1.2.0` with accurate architecture description (removed stale "via Voice Monkey" text) and exposed `version`, `verify_alexa_signature`, `cryptography_available`, and `skill_id_configured` in `/health`.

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
