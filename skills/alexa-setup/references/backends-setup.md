# Beginner Setup Guide — Backends (`antigravity`, `dsh`, `claude`, `codex`)

Pick **one** main backend to set as `BACKEND=` in `bridge\.env`. You do not need to install the other three.

All commands below are ready to copy-paste in **Windows PowerShell 5.1**.

> **Tip (certificate error with `npm`):** If `npm install` ever prints `UNABLE_TO_VERIFY_LEAF_SIGNATURE`, keep `$env:NODE_OPTIONS='--use-system-ca'` before the command (it tells Node.js to trust Windows certificates).

---

## Option 1: `antigravity` *(default — easiest if you already use Antigravity)*

You do not need to install any extra CLI.

1. In `bridge\.env`, set:
   ```env
   BACKEND=antigravity
   ```
2. Open the Antigravity app and run `/alexa-setup` — it fills `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` automatically.
   *(Those two values rotate every time Antigravity restarts; running `bridge\scripts\start.ps1` from inside Antigravity re-syncs them automatically.)*
3. Projects are discovered automatically (best-effort) — no extra setup needed. If you also want voice *"create project"* to create folders automatically, set `PROJECTS_BASE_DIR=C:\Path\To\Projects`.

---

## Option 2: `claude` (Claude Code CLI — Anthropic)

Needs **Node.js** installed (`node --version` to check) and an Anthropic/Claude account.

1. **Install:**
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; npm install -g @anthropic-ai/claude-code
   ```
2. **Sign in (one time):** run `claude` inside PowerShell and follow the browser login prompt. (After signing in, type `/exit` to close it.)
3. **Verify it works:**
   ```powershell
   claude --version
   claude -p "Reply with just: OK"
   ```
4. **Configure `bridge\.env`:**
   ```env
   BACKEND=claude
   PROJECTS_BASE_DIR=C:\Path\To\Your\Projects
   ```
   *(If `claude` is not found on `PATH`, run `where.exe claude` and put the full path in `CLAUDE_BIN=`.)*

---

## Option 3: `codex` (OpenAI Codex CLI — ChatGPT/OpenAI)

Needs **Node.js** installed and a ChatGPT/OpenAI account (or `OPENAI_API_KEY`).

1. **Install:**
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; npm install -g @openai/codex
   ```
2. **Sign in (one time):** run `codex` inside PowerShell and follow the login prompt (or set your `OPENAI_API_KEY` environment variable in Windows — **never** paste keys into chat or commit them).
3. **Verify it works:**
   ```powershell
   codex --version
   codex exec "Reply with just: OK"
   ```
4. **Configure `bridge\.env`:**
   ```env
   BACKEND=codex
   PROJECTS_BASE_DIR=C:\Path\To\Your\Projects
   ```
   *(If `codex` is not found on `PATH`, run `where.exe codex` and put the full path in `CODEX_BIN=`.)*

---

## Option 4: `dsh` (DeepSeek Harness)

Needs **Node.js** installed and a DeepSeek API key / configured profile.

1. **Install:**
   ```powershell
   $env:NODE_OPTIONS='--use-system-ca'; npm install -g @deepseek-ai/dsh
   ```
2. **Configure credentials (one time):** run `dsh` once or follow its setup documentation (`https://github.com/deepseek-ai/deepseek-harness`) to configure your model/API key in your own profile. Do **not** paste API keys into chat.
3. **Verify headless mode works:**
   ```powershell
   dsh --version
   dsh --profile headless "Reply with just: OK"
   ```
4. **Configure `bridge\.env`:**
   ```env
   BACKEND=dsh
   PROJECTS_BASE_DIR=C:\Path\To\Your\Projects
   ```
   *(If `dsh` is not found on `PATH`, run `where.exe dsh` and put the full path in `DSH_BIN=`.)*

---

## Mixing different agents per project (optional)

Even with one default `BACKEND` in `bridge\.env`, you can send specific projects to another backend in `bridge\config.json`:

```json
{
  "projects": {
    "website": { "path": "C:\\Projects\\website", "backend": "claude" },
    "api": { "path": "C:\\Projects\\api", "backend": "codex" },
    "scripts": { "path": "C:\\Projects\\scripts", "backend": "dsh" }
  }
}
```

## Quick check before starting Alexa

Double-click `bridge\scripts\Start.bat` (or run `bridge\scripts\start.ps1`). Look for `[OK]` lines confirming your backend binary and `PROJECTS_BASE_DIR` (or Antigravity credentials) are ready.

> **Why are keys not copied into `bridge\.env`?** `dsh`, `claude`, and `codex` store their own persistent login/env auth safely. Keeping credentials in their own official config avoids duplicating API keys across files. Only Antigravity rotates a local port + CSRF token on every restart, so `start.ps1` syncs only those two values.
