"""Outbound TTS routing (local alexa-remote2, Voice Monkey fallback, Windows System.Speech).

Extracted from server.py to keep HTTP routing cleanly separated from voice delivery.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import os
import re
import subprocess
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("alexa_bridge.tts")


class TTSProvider(ABC):
    """Formal interface for outbound voice notification providers."""

    name: str = "base"

    @abstractmethod
    def speak(self, clean_text: str, settings: dict[str, Any]) -> bool:
        """Deliver a single announcement; return True on success."""


def http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body else {}


def is_within_quiet_hours(quiet_hours: Any, now: dt.datetime | None = None) -> bool:
    if not isinstance(quiet_hours, dict) or not quiet_hours.get("enabled"):
        return False
    m_start = re.match(r"^(\d{1,2}):(\d{2})$", str(quiet_hours.get("start", "")).strip())
    m_end = re.match(r"^(\d{1,2}):(\d{2})$", str(quiet_hours.get("end", "")).strip())
    if not m_start or not m_end:
        return False
    start = int(m_start.group(1)) * 60 + int(m_start.group(2))
    end = int(m_end.group(1)) * 60 + int(m_end.group(2))
    if start == end:
        return False
    ts = now or dt.datetime.now()
    current = ts.hour * 60 + ts.minute
    if start < end:
        return start <= current < end
    return current >= start or current < end


def read_live_tts_settings(base_dir: Path) -> dict[str, Any]:
    """Read live TTS provider settings from env / bridge/.env without requiring restart."""
    values: dict[str, str] = {}
    env_path = base_dir / ".env"
    if env_path.is_file():
        try:
            for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
                s = raw_line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass

    def pick(key: str, default: str = "") -> str:
        return (values.get(key) or os.environ.get(key, "") or default).strip()

    provider = pick("TTS_PROVIDER", "auto").lower()
    if provider not in ("auto", "alexa_remote", "voicemonkey", "windows_tts"):
        provider = "auto"
    remote_port = pick("ALEXA_REMOTE_PORT", "8788") or "8788"
    return {
        "provider": provider,
        "alexa_remote_url": pick("ALEXA_REMOTE_URL", f"http://127.0.0.1:{remote_port}/announce"),
        "alexa_remote_device": pick("ALEXA_REMOTE_DEVICE", ""),
        "alexa_remote_mode": "announcement" if pick("ALEXA_REMOTE_MODE", "speak").lower() == "announcement" else "speak",
        "fallback_windows": pick("TTS_FALLBACK_WINDOWS", "false").lower() in ("1", "true", "yes", "on"),
        "vm_token": pick("VOICEMONKEY_TOKEN", ""),
        "vm_device": pick("VOICEMONKEY_DEVICE", ""),
        "vm_api_version": pick("VOICEMONKEY_API_VERSION", "v3").lower(),
        "vm_url": pick("VOICEMONKEY_URL", ""),
    }


def send_via_alexa_remote(clean_text: str, settings: dict[str, Any]) -> bool:
    payload: dict[str, Any] = {
        "speech": clean_text,
        "mode": settings["alexa_remote_mode"],
    }
    if settings["alexa_remote_device"]:
        payload["device"] = settings["alexa_remote_device"]
    url = settings["alexa_remote_url"]
    reload_url = re.sub(r"/announce/?$", "/reload", url, flags=re.IGNORECASE)

    for attempt in (1, 2):
        try:
            http_post_json(url, payload, {}, timeout=8.0)
            if attempt > 1:
                log.info("Local alexa-remote2 recovered after one-shot /reload retry.")
            log.info("Local alexa-remote2 announcement sent (%d chars).", len(clean_text))
            return True
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            login_required = False
            try:
                login_required = bool(json.loads(body).get("loginRequired"))
            except Exception:
                pass
            if login_required:
                log.warning("Local alexa-remote2 requires browser login (daemon opens page automatically).")
                return False
            log.warning("Local alexa-remote2 HTTP %s (attempt %d/2): %s", exc.code, attempt, body[:200])
            if attempt == 1 and exc.code in (500, 503):
                try:
                    http_post_json(reload_url, {}, {}, timeout=10.0)
                except Exception as rel_exc:
                    log.warning("Local alexa-remote2 /reload failed: %s", rel_exc)
                    return False
                continue
            return False
        except Exception as exc:
            log.warning("Local alexa-remote2 unavailable: %s", exc)
            return False
    return False


def send_via_windows_tts(clean_text: str) -> bool:
    if os.name != "nt":
        return False
    b64 = base64.b64encode(clean_text.encode("utf-8")).decode("ascii")
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$t = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:ALEXA_TTS_B64)); "
        "$s.Speak($t)"
    )
    try:
        env = {**os.environ, "ALEXA_TTS_B64": b64}
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps],
            env=env,
            timeout=25,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        log.info("Windows TTS fallback spoken (%d chars).", len(clean_text))
        return True
    except Exception as exc:
        log.warning("Windows TTS fallback failed: %s", exc)
        return False


def send_via_voicemonkey_http(clean_text: str, settings: dict[str, Any]) -> bool:
    token = settings["vm_token"]
    device = settings["vm_device"]
    if not token or not device:
        log.warning("Voice Monkey not configured (missing VOICEMONKEY_TOKEN or VOICEMONKEY_DEVICE).")
        return False

    if settings["vm_api_version"] == "v2":
        url = settings["vm_url"] or "https://api-v2.voicemonkey.io/announcement"
        payload: dict[str, Any] = {"token": token, "device": device, "text": clean_text}
        headers: dict[str, str] = {}
    else:
        url = settings["vm_url"] or "https://api-v3.voicemonkey.io/announce"
        payload = {"device": device, "speech": clean_text}
        headers = {"Authorization": f"Bearer {token}"}

    try:
        http_post_json(url, payload, headers, timeout=15.0)
        log.info("Voice Monkey announcement sent (%d chars).", len(clean_text))
        return True
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        log.error("Voice Monkey HTTP %s: %s", exc.code, body[:300])
        return False
    except Exception as exc:
        log.error("Voice Monkey request failed: %s", exc)
        return False


class AlexaRemoteTTSProvider(TTSProvider):
    name = "alexa_remote"

    def speak(self, clean_text: str, settings: dict[str, Any]) -> bool:
        return send_via_alexa_remote(clean_text, settings)


class VoiceMonkeyTTSProvider(TTSProvider):
    name = "voicemonkey"

    def speak(self, clean_text: str, settings: dict[str, Any]) -> bool:
        return send_via_voicemonkey_http(clean_text, settings)


class WindowsTTSProvider(TTSProvider):
    name = "windows_tts"

    def speak(self, clean_text: str, settings: dict[str, Any]) -> bool:
        return send_via_windows_tts(clean_text)


DEFAULT_TTS_PROVIDERS: dict[str, TTSProvider] = {
    "alexa_remote": AlexaRemoteTTSProvider(),
    "voicemonkey": VoiceMonkeyTTSProvider(),
    "windows_tts": WindowsTTSProvider(),
}


def speak_text(
    text: str,
    *,
    base_dir: Path,
    load_shared_config: Callable[[], dict[str, Any]],
    force: bool = False,
    providers: dict[str, TTSProvider] | None = None,
) -> bool:
    """Dispatch a TTS announcement using the configured local/unlimited or cloud provider."""
    clean_text = " ".join(text.strip().split())
    if not clean_text:
        return False

    if not force:
        shared = load_shared_config()
        if shared.get("enabled") is False:
            log.info("Skipping announcement (notifier disabled in shared config.json).")
            return False
        if is_within_quiet_hours(shared.get("quietHours")):
            log.info("Skipping announcement (quietHours active).")
            return False

    settings = read_live_tts_settings(base_dir)
    provider = settings["provider"]
    if provider == "alexa_remote":
        order = ["alexa_remote"]
    elif provider == "windows_tts":
        order = ["windows_tts"]
    elif provider == "voicemonkey":
        order = ["voicemonkey", "alexa_remote"]
    else:
        order = ["alexa_remote", "voicemonkey"]

    if settings["fallback_windows"] and "windows_tts" not in order:
        order.append("windows_tts")

    registry = providers if providers is not None else DEFAULT_TTS_PROVIDERS
    for target in order:
        impl = registry.get(target)
        if impl and impl.speak(clean_text, settings):
            return True
    return False
