#!/usr/bin/env bash
# Lightweight macOS / Linux launcher for Alexa Agent Bridge.
# Starts bridge/server.py, optional local alexa-remote2 TTS daemon, and the
# configured tunnel (tailscale funnel or cloudflared quick tunnel).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PLUGIN_ROOT="$(cd "$BRIDGE_DIR/.." && pwd)"
ENV_FILE="$BRIDGE_DIR/.env"
URL_FILE="$BRIDGE_DIR/last_tunnel_url.txt"
COOKIE_FILE="${ALEXA_REMOTE_HOME:-$HOME/.alexa-agent-bridge/local-tts}/alexa-cookie.json"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[ERROR] Missing $ENV_FILE. Copy bridge/.env.example to bridge/.env first." >&2
  exit 1
fi

read_env() {
  local key="$1"
  local line
  line="$(grep -E "^[[:space:]]*${key}=" "$ENV_FILE" | tail -n 1 || true)"
  line="${line#*=}"
  line="${line%\"}"
  line="${line#\"}"
  line="${line%\'}"
  line="${line#\'}"
  printf '%s' "$line"
}

PORT="$(read_env BRIDGE_PORT)"
PORT="${PORT:-8787}"
REMOTE_PORT="$(read_env ALEXA_REMOTE_PORT)"
REMOTE_PORT="${REMOTE_PORT:-8788}"
TUNNEL_PROVIDER="$(read_env TUNNEL_PROVIDER | tr '[:upper:]' '[:lower:]')"
TUNNEL_PROVIDER="${TUNNEL_PROVIDER:-cloudflared}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "[ERROR] python3 not found." >&2
  exit 1
fi

# 1. Start server.py if not already responding
if curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  echo "[OK] server.py already running on port ${PORT}."
else
  echo "[..] Starting server.py on port ${PORT}..."
  nohup "$PYTHON_BIN" "$BRIDGE_DIR/server.py" >> "$BRIDGE_DIR/server.log" 2>&1 &
  sleep 1
  if ! curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
    echo "[ERROR] server.py failed to start. Check $BRIDGE_DIR/server.log." >&2
    exit 1
  fi
  echo "[OK] server.py started."
fi

# 2. Start optional local alexa-remote2 TTS daemon when cookie exists
if [[ -f "$COOKIE_FILE" ]] && command -v node >/dev/null 2>&1; then
  if curl -fsS --max-time 2 "http://127.0.0.1:${REMOTE_PORT}/health" >/dev/null 2>&1; then
    echo "[OK] alexa-remote2 daemon already running on port ${REMOTE_PORT}."
  else
    nohup node "$PLUGIN_ROOT/scripts/alexa-remote-daemon.js" --serve >> "$PLUGIN_ROOT/logs/notifier.log" 2>&1 &
    echo "[OK] Started alexa-remote2 daemon on port ${REMOTE_PORT}."
  fi
fi

# 3. Ensure HTTPS tunnel is running
if [[ "$TUNNEL_PROVIDER" == "tailscale" ]]; then
  if ! command -v tailscale >/dev/null 2>&1; then
    echo "[ERROR] tailscale not found. Install from https://tailscale.com/download" >&2
    exit 1
  fi
  tailscale funnel --bg --https=443 "http://127.0.0.1:${PORT}" >/dev/null 2>&1 || true
  DNS_NAME="$(tailscale status --json | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin).get("Self",{}).get("DNSName","").rstrip("."))')"
  if [[ -z "$DNS_NAME" ]]; then
    echo "[ERROR] Could not determine Tailscale DNS name. Run: tailscale up" >&2
    exit 1
  fi
  ENDPOINT_URL="https://${DNS_NAME}/alexa"
  printf '%s' "$ENDPOINT_URL" > "$URL_FILE"
  echo "[OK] Tailscale Funnel endpoint: ${ENDPOINT_URL}"
  echo "     (Use SSL certificate type 'Trusted' in Amazon Developer Console.)"
else
  if ! command -v cloudflared >/dev/null 2>&1; then
    echo "[ERROR] cloudflared not found. Install from https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/" >&2
    exit 1
  fi
  pkill -f "cloudflared tunnel --url http://127.0.0.1:${PORT}" >/dev/null 2>&1 || true
  rm -f "$BRIDGE_DIR/cloudflared.log"
  nohup cloudflared tunnel --url "http://127.0.0.1:${PORT}" --logfile "$BRIDGE_DIR/cloudflared.log" >/dev/null 2>&1 &
  TUNNEL_URL=""
  for _ in $(seq 1 40); do
    sleep 0.5
    if [[ -f "$BRIDGE_DIR/cloudflared.log" ]]; then
      TUNNEL_URL="$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$BRIDGE_DIR/cloudflared.log" | head -n 1 || true)"
      [[ -n "$TUNNEL_URL" ]] && break
    fi
  done
  if [[ -z "$TUNNEL_URL" ]]; then
    echo "[ERROR] Could not capture Cloudflare Tunnel URL. See $BRIDGE_DIR/cloudflared.log" >&2
    exit 1
  fi
  ENDPOINT_URL="${TUNNEL_URL}/alexa"
  printf '%s' "$ENDPOINT_URL" > "$URL_FILE"
  echo "[OK] Cloudflare Tunnel endpoint: ${ENDPOINT_URL}"
  echo "     (Use SSL certificate type 'Wildcard' in Amazon Developer Console.)"
fi

echo "Alexa Agent Bridge is ready."
