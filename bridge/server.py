#!/usr/bin/env python3
"""Multi-agent, multilingual Alexa bridge (Python 3.10+, optional cryptography).

Connects an Amazon Alexa Custom Skill -> local alexa-remote2 TTS (or optional
Voice Monkey / Windows TTS) -> Antigravity | DeepSeek Harness (dsh) | Claude Code | OpenAI Codex CLI,
with SQLite persistence, SSE monitoring UI, concurrency control, and optional hardened Docker sandbox.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hmac
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = BASE_DIR.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from alexa_intents import (
    build_agent_prompt as _build_agent_prompt_helper,
    build_alexa_response,
    format_starting_speech as _format_starting_speech_helper,
    format_status_speech as _format_status_speech_helper,
    match_project_alias as _match_project_alias,
)
from alexa_security import AlexaVerificationError, HAS_CRYPTOGRAPHY, verify_alexa_request
from backends import BACKEND_CLASSES, get_backend
from backends.base import AgentBackend, create_project_folder
from instance_lock import InstanceLock, InstanceLockError
from sandbox import (
    classify_error,
    get_docker_status,
    get_sandbox_config,
    normalize_permission_profile,
    redact_secrets,
    set_sandbox_config,
)
from task_store import EventBus, TaskScheduler, TaskStore
from tts import is_within_quiet_hours, speak_text as _speak_text
from i18n import (
    SUPPORTED_ALEXA_LOCALES,
    extract_agent_override,
    get_agent_display_name,
    load_locale,
    match_create_prefix,
    normalize_key,
    parse_command,
    parse_create_command,
    resolve_agent_alias,
    t,
)

class _SecretRedactingFormatter(logging.Formatter):
    """Redact known API keys, JWTs, PEM blocks, and Bearer tokens across message AND tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


SERVER_LOG_FILE = BASE_DIR / "server.log"
_log_fmt = _SecretRedactingFormatter("%(asctime)s [%(levelname)s] %(message)s")
_stream_h = logging.StreamHandler()
_file_h = logging.FileHandler(SERVER_LOG_FILE, encoding="utf-8")
_stream_h.setFormatter(_log_fmt)
_file_h.setFormatter(_log_fmt)
logging.basicConfig(level=logging.INFO, handlers=[_stream_h, _file_h])
log = logging.getLogger("alexa_bridge")


def load_dotenv(path: Path, override: bool = False) -> None:
    """Minimal .env loader (optionally refreshes already-set environment variables)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and (override or key not in os.environ):
            os.environ[key] = value


load_dotenv(BASE_DIR / ".env")

HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("BRIDGE_PORT", "8787") or "8787")
DEFAULT_BACKEND = os.environ.get("BACKEND", "antigravity").strip().lower() or "antigravity"
BRIDGE_LOCALE = os.environ.get("BRIDGE_LOCALE", "en-US").strip() or "en-US"
DEFAULT_PROJECT_ID = os.environ.get("DEFAULT_PROJECT_ID", "").strip()
DEFAULT_PROJECT_NAME = os.environ.get("DEFAULT_PROJECT_NAME", "").strip()
PROJECTS_BASE_DIR = os.environ.get("PROJECTS_BASE_DIR", "").strip()

ALEXA_SKILL_ID = os.environ.get("ALEXA_SKILL_ID", "").strip()
VERIFY_ALEXA_SIGNATURE = os.environ.get("VERIFY_ALEXA_SIGNATURE", "true").strip().lower() not in ("0", "false", "no", "off")
REQUIRE_ALEXA_SKILL_ID = os.environ.get(
    "REQUIRE_ALEXA_SKILL_ID",
    "true" if VERIFY_ALEXA_SIGNATURE else "false",
).strip().lower() not in ("0", "false", "no", "off")
MAX_CONCURRENT_TASKS = max(1, int(os.environ.get("MAX_CONCURRENT_TASKS", "2") or "2"))
NOTIFY_SECRET = os.environ.get("NOTIFY_SECRET", "").strip()
REQUIRE_NOTIFY_SECRET = os.environ.get("REQUIRE_NOTIFY_SECRET", "false").strip().lower() not in ("0", "false", "no", "off")
ALEXA_DEFAULT_PERMISSION_PROFILE = normalize_permission_profile(os.environ.get("ALEXA_DEFAULT_PERMISSION_PROFILE", "trusted"))

VOICEMONKEY_TOKEN = os.environ.get("VOICEMONKEY_TOKEN", "").strip()
VOICEMONKEY_DEVICE = os.environ.get("VOICEMONKEY_DEVICE", "").strip()
VOICEMONKEY_API_VERSION = os.environ.get("VOICEMONKEY_API_VERSION", "v3").strip().lower()
VOICEMONKEY_URL = os.environ.get("VOICEMONKEY_URL", "").strip()
AUTO_HEAL_ON_ERROR = os.environ.get("AUTO_HEAL_ON_ERROR", "true").strip().lower() not in ("0", "false", "no", "off")

BRIDGE_CONFIG_PATH = BASE_DIR / "config.json"
SHARED_CONFIG_PATH = PLUGIN_ROOT / "config.json"

_notified_conversations: set[str] = set()
_notified_lock = threading.Lock()

TASKS_DB_PATH = Path(os.environ.get("TASKS_DB_PATH", "").strip() or (BASE_DIR / "tasks.db"))
UI_INDEX_PATH = BASE_DIR / "ui" / "index.html"
EVENT_BUS = EventBus()
TASK_STORE = TaskStore(TASKS_DB_PATH, EVENT_BUS)
TASK_SCHEDULER = TaskScheduler(max_concurrent=MAX_CONCURRENT_TASKS)


def _is_notified(conv_id: str) -> bool:
    with _notified_lock:
        return conv_id in _notified_conversations


def _mark_notified(conv_id: str) -> None:
    if not conv_id:
        return
    with _notified_lock:
        _notified_conversations.add(conv_id)
        if len(_notified_conversations) > 500:
            _notified_conversations.clear()


def load_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not parse %s: %s", path.name, exc)
        return {}


def _save_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _load_initial_sandbox_config() -> None:
    cfg = load_json_file(BRIDGE_CONFIG_PATH)
    mode = str(cfg.get("sandboxMode") or os.environ.get("SANDBOX_MODE") or "host").strip().lower()
    if mode not in ("host", "docker"):
        mode = "host"
    image = str(cfg.get("sandboxDockerImage") or os.environ.get("SANDBOX_DOCKER_IMAGE") or "python:3.12-slim").strip()
    cpus = cfg.get("sandboxDockerCpus", os.environ.get("SANDBOX_DOCKER_CPUS", 2))
    mem = cfg.get("sandboxDockerMemoryGb", os.environ.get("SANDBOX_DOCKER_MEMORY_GB", 2))
    set_sandbox_config(mode=mode, docker_image=image or "python:3.12-slim", docker_cpus=cpus, docker_memory_gb=mem)


_load_initial_sandbox_config()


def load_bridge_projects() -> dict[str, Any]:
    """Load optional project overrides/aliases from bridge/config.json and PROJECT_MAP env."""
    projects: dict[str, Any] = {}
    cfg = load_json_file(BRIDGE_CONFIG_PATH)
    raw_projects = cfg.get("projects", {})
    if isinstance(raw_projects, dict):
        projects.update(raw_projects)

    env_map = os.environ.get("PROJECT_MAP", "").strip()
    if env_map:
        try:
            parsed = json.loads(env_map)
            if isinstance(parsed, dict):
                projects.update(parsed)
        except json.JSONDecodeError as exc:
            log.warning("Invalid PROJECT_MAP JSON: %s", exc)
    return projects


def load_shared_notifier_config() -> dict[str, Any]:
    """Read shared notifier settings (enabled, quietHours, projectAliases) from plugin config.json."""
    return load_json_file(SHARED_CONFIG_PATH)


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


def display_project_name(project_name: str) -> str:
    """Apply optional spoken pronunciation alias from shared config.json."""
    shared = load_shared_notifier_config()
    aliases = shared.get("projectAliases", {})
    if isinstance(aliases, dict) and project_name:
        norm_in = normalize_key(project_name)
        for k, v in aliases.items():
            if v and (k.lower() == project_name.lower() or normalize_key(k) == norm_in):
                return str(v).strip()
    return project_name


def _select_backend_for_project(
    project_name: str,
    overrides: dict[str, Any],
    backend_override: str = "",
) -> AgentBackend:
    """Pick explicit voice override -> per-project config.json override -> DEFAULT_BACKEND."""
    explicit = (backend_override or "").strip().lower()
    if explicit in BACKEND_CLASSES:
        return get_backend(explicit)
    norm_name = normalize_key(project_name)
    for key, val in overrides.items():
        if isinstance(val, dict) and normalize_key(key) == norm_name:
            override_backend = str(val.get("backend", "")).strip().lower()
            if override_backend in BACKEND_CLASSES:
                return get_backend(override_backend)
    return get_backend(DEFAULT_BACKEND)


def _list_all_projects(backend: AgentBackend | None = None) -> dict[str, str]:
    overrides = load_bridge_projects()
    active = backend or get_backend(DEFAULT_BACKEND)
    mapping = active.list_projects(overrides)
    # Also include projects from Antigravity/folder discovery for explicit voice switching
    # (e.g., saying "delta arena" when default backend is antigravity, or vice-versa).
    if PROJECTS_BASE_DIR and active.name == "antigravity":
        from backends.base import discover_folders

        for norm, folder in discover_folders(PROJECTS_BASE_DIR).items():
            mapping.setdefault(norm, folder)
    # Also include any explicitly configured cross-backend entries so fuzzy matching sees them.
    for name, val in overrides.items():
        norm = normalize_key(name)
        if not norm or norm in mapping:
            continue
        if isinstance(val, str) and val.strip():
            mapping[norm] = val.strip()
        elif isinstance(val, dict):
            target = str(val.get("projectId") or val.get("path") or "").strip()
            if target:
                mapping[norm] = target
    return mapping


def _resolve_target(project_name: str, backend: AgentBackend, overrides: dict[str, Any]) -> str:
    target = backend.resolve_project(project_name, overrides, default_target="")
    if target:
        return target
    return DEFAULT_PROJECT_ID if backend.name == "antigravity" else ""


def _build_agent_prompt(
    task: str,
    project_name: str,
    tag_id: str,
    locale_data: dict[str, Any],
    backend_name: str,
) -> str:
    return _build_agent_prompt_helper(
        task, project_name, tag_id, locale_data, backend_name, port=PORT, notify_secret=NOTIFY_SECRET
    )


def speak_via_voicemonkey(text: str, force: bool = False) -> bool:
    """Dispatch a TTS announcement using the configured local/unlimited or cloud provider."""
    return _speak_text(text, base_dir=BASE_DIR, load_shared_config=load_shared_notifier_config, force=force)


def _announce_result(
    result_ok: bool,
    project_name: str,
    summary: str,
    locale_data: dict[str, Any],
    already_notified: bool,
    backend_id: str = "",
) -> None:
    if already_notified:
        return
    spoken_name = display_project_name(project_name)
    agent_label = get_agent_display_name(backend_id, locale_data) if backend_id else ""
    if not result_ok:
        if agent_label and locale_data.get("speech", {}).get("offline_agent"):
            speak_via_voicemonkey(t(locale_data, "offline_agent", name=spoken_name, agent=agent_label))
        else:
            speak_via_voicemonkey(t(locale_data, "offline", name=spoken_name))
        return
    if summary:
        if agent_label and locale_data.get("speech", {}).get("mission_done_agent_summary"):
            speak_via_voicemonkey(
                t(locale_data, "mission_done_agent_summary", name=spoken_name, agent=agent_label, summary=summary)
            )
        else:
            speak_via_voicemonkey(t(locale_data, "mission_done_summary", name=spoken_name, summary=summary))
    else:
        if agent_label and locale_data.get("speech", {}).get("mission_done_agent"):
            speak_via_voicemonkey(t(locale_data, "mission_done_agent", name=spoken_name, agent=agent_label))
        else:
            speak_via_voicemonkey(t(locale_data, "mission_done", name=spoken_name))


def _refresh_env_once() -> None:
    """Reload bridge/.env to pick up rotated credentials/paths before retrying once."""
    load_dotenv(BASE_DIR / ".env", override=True)


def _refresh_antigravity_endpoint() -> None:
    """Pick up updated ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN from bridge/.env."""
    env_path = BASE_DIR / ".env"
    if not env_path.is_file():
        return
    try:
        old_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
                val = value.strip().strip('"').strip("'")
                if val:
                    os.environ[key] = val
        new_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        if old_addr and new_addr and old_addr != new_addr:
            log.info("Detected updated Antigravity endpoint: %s -> %s", old_addr, new_addr)
    except OSError as exc:
        log.warning("Could not refresh Antigravity endpoint from .env: %s", exc)


def _run_with_one_shot_heal(
    project_name: str,
    task: str,
    locale_data: dict[str, Any],
    tag_id: str,
    is_create: bool = False,
    created_path: Path | None = None,
    backend_override: str = "",
    task_id: int | None = None,
) -> tuple[bool, str, bool, str, bool, str, str, str]:
    """Run a task; on transient error, reload env/projects once and retry once.

    Returns (ok, summary, already_notified, backend_name, cancelled, error_class, error_message, raw_output).
    """
    max_attempts = 2 if AUTO_HEAL_ON_ERROR else 1
    last_result = None
    last_backend_name = backend_override or DEFAULT_BACKEND

    on_start = (lambda pid: TASK_STORE.set_pid(task_id, pid)) if task_id is not None else None
    should_cancel = (lambda: TASK_STORE.is_cancel_requested(task_id)) if task_id is not None else None
    on_heartbeat = (lambda: TASK_STORE.heartbeat(task_id)) if task_id is not None else None
    perm_profile = "trusted"
    if task_id is not None:
        t_rec = TASK_STORE.get_task(task_id)
        if t_rec:
            perm_profile = normalize_permission_profile(str(t_rec.get("permissionProfile") or "trusted"))

    for attempt in range(1, max_attempts + 1):
        if should_cancel and should_cancel():
            return False, "", False, last_backend_name, True, "cancelled", "Cancelled before start.", ""
        overrides = load_bridge_projects()
        backend = _select_backend_for_project(project_name, overrides, backend_override=backend_override)
        last_backend_name = backend.name
        if task_id is not None:
            TASK_STORE.mark_running(task_id, backend=backend.name)
        if backend.name == "antigravity":
            _refresh_antigravity_endpoint()
        if is_create:
            default_task = str(locale_data.get("default_create_task", "Initialize the basic project structure."))
            folder_note = (
                f"Project directory created at: {created_path}\n"
                if created_path
                else "PROJECTS_BASE_DIR is not configured; suggest where to save files.\n"
            )
            full_task = f"New project: {project_name}\n{folder_note}Initial task: {task or default_task}"
            prompt = _build_agent_prompt(full_task, project_name, tag_id, locale_data, backend.name)
            target = str(created_path) if created_path and backend.name != "antigravity" else ""
            run_task_text = task or default_task
        else:
            target = _resolve_target(project_name, backend, overrides)
            prompt = _build_agent_prompt(task, project_name, tag_id, locale_data, backend.name)
            run_task_text = task

        last_result = backend.run_task(
            project_name=project_name,
            target=target,
            task=run_task_text,
            prompt=prompt,
            tag_id=tag_id,
            locale_data=locale_data,
            is_notified=_is_notified,
            on_start=on_start,
            should_cancel=should_cancel,
            on_heartbeat=on_heartbeat,
            permission_profile=perm_profile,
        )
        raw_out = getattr(last_result, "raw_output", "") or ""
        if getattr(last_result, "cancelled", False):
            return False, "", False, backend.name, True, "cancelled", last_result.error or "Cancelled by user.", raw_out
        if last_result.ok or last_result.already_notified:
            if attempt > 1:
                log.info("[AUTO-HEAL] Retry succeeded for '%s' (backend=%s).", project_name, backend.name)
            return last_result.ok, last_result.summary, last_result.already_notified, backend.name, False, "", "", raw_out

        err_class = getattr(last_result, "error_class", "") or classify_error(last_result.error)
        log.error(
            "[%s] %s failed (attempt %d/%d, class=%s) for '%s': %s",
            backend.name,
            "Create project" if is_create else "Task",
            attempt,
            max_attempts,
            err_class,
            project_name,
            last_result.error,
        )
        # Do not retry deterministic failures (sandbox, explicit cancel, missing CLI/config).
        if err_class in NON_RETRYABLE_ERROR_CLASSES:
            return False, last_result.summary, last_result.already_notified, backend.name, False, err_class, last_result.error, raw_out
        if attempt < max_attempts:
            log.info("[AUTO-HEAL] Reloading bridge/.env and project map, then retrying once...")
            _refresh_env_once()

    assert last_result is not None
    final_class = getattr(last_result, "error_class", "") or classify_error(last_result.error)
    raw_out = getattr(last_result, "raw_output", "") or ""
    return False, last_result.summary, last_result.already_notified, last_backend_name, False, final_class, last_result.error, raw_out


def dispatch_task(
    project_name: str,
    task: str,
    locale_data: dict[str, Any],
    backend_override: str = "",
    task_id: int | None = None,
    origin: str = "alexa",
) -> None:
    tag_id = f"alexa-{task_id}" if task_id is not None else f"alexa-{int(time.time() * 1000)}"
    if task_id is None:
        created = TASK_STORE.create_task(
            backend=backend_override or DEFAULT_BACKEND,
            project=project_name,
            task_text=task,
            origin=origin,
            tag_id=tag_id,
        )
        task_id = int(created["id"])

    ok, summary, already_notified, used_backend, cancelled, err_class, err_msg, raw_out = _run_with_one_shot_heal(
        project_name=project_name,
        task=task,
        locale_data=locale_data,
        tag_id=tag_id,
        is_create=False,
        backend_override=backend_override,
        task_id=task_id,
    )
    t_rec = TASK_STORE.get_task(task_id)
    perm_profile = normalize_permission_profile(str((t_rec or {}).get("permissionProfile") or "trusted"))
    if perm_profile == "restricted":
        summary = redact_secrets(summary)[:280]
        raw_out = redact_secrets(raw_out)
        err_msg = redact_secrets(err_msg)
    if cancelled:
        TASK_STORE.finish_task(task_id, "cancelled", error_class="cancelled", error_message=err_msg, output_log=raw_out)
        return
    if ok or already_notified:
        TASK_STORE.finish_task(task_id, "done", summary=summary, output_log=raw_out)
    else:
        TASK_STORE.finish_task(task_id, "failed", error_class=err_class, error_message=err_msg, output_log=raw_out)

    _announce_result(
        ok,
        project_name,
        summary,
        locale_data,
        already_notified,
        backend_id=used_backend if backend_override else "",
    )


def dispatch_create_project(
    project_name: str,
    task: str,
    locale_data: dict[str, Any],
    backend_override: str = "",
    task_id: int | None = None,
    origin: str = "alexa",
) -> None:
    tag_id = f"alexa-{task_id}" if task_id is not None else f"alexa-{int(time.time() * 1000)}"
    if task_id is None:
        created = TASK_STORE.create_task(
            backend=backend_override or DEFAULT_BACKEND,
            project=project_name,
            task_text=task or "(create project)",
            origin=origin,
            tag_id=tag_id,
        )
        task_id = int(created["id"])

    created_path: Path | None = None
    try:
        created_path = create_project_folder(PROJECTS_BASE_DIR, project_name)
    except Exception as exc:
        log.error("Failed to create folder for '%s': %s", project_name, exc)
        TASK_STORE.finish_task(task_id, "failed", error_class="config", error_message=str(exc))
        speak_via_voicemonkey(t(locale_data, "folder_error", name=display_project_name(project_name)))
        return

    ok, summary, already_notified, used_backend, cancelled, err_class, err_msg, raw_out = _run_with_one_shot_heal(
        project_name=project_name,
        task=task,
        locale_data=locale_data,
        tag_id=tag_id,
        is_create=True,
        created_path=created_path,
        backend_override=backend_override,
        task_id=task_id,
    )
    t_rec = TASK_STORE.get_task(task_id)
    perm_profile = normalize_permission_profile(str((t_rec or {}).get("permissionProfile") or "trusted"))
    if perm_profile == "restricted":
        summary = redact_secrets(summary)[:280]
        raw_out = redact_secrets(raw_out)
        err_msg = redact_secrets(err_msg)
    if cancelled:
        TASK_STORE.finish_task(task_id, "cancelled", error_class="cancelled", error_message=err_msg, output_log=raw_out)
        return
    if ok or already_notified:
        TASK_STORE.finish_task(task_id, "done", summary=summary, output_log=raw_out)
    else:
        TASK_STORE.finish_task(task_id, "failed", error_class=err_class, error_message=err_msg, output_log=raw_out)

    _announce_result(
        ok,
        project_name,
        summary,
        locale_data,
        already_notified,
        backend_id=used_backend if backend_override else "",
    )


NON_RETRYABLE_ERROR_CLASSES = frozenset({"sandbox", "cancelled", "config"})


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "AlexaAgentBridge/1.7.3"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s - %s", self.client_address[0], fmt % args)

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        if status == 200 and getattr(self, "_active_alexa_req_id", ""):
            rid = self._active_alexa_req_id
            self._active_alexa_req_id = ""
            try:
                TASK_STORE.store_request_response(rid, body, ttl_seconds=300.0)
            except Exception:
                pass
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_raw_and_json(self) -> tuple[bytes, dict[str, Any]]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return b"", {}
        if length > 1024 * 1024:
            raise ValueError("Payload too large")
        raw_bytes = self.rfile.read(length)
        text = raw_bytes.decode("utf-8")
        data = json.loads(text) if text else {}
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")
        return raw_bytes, data

    _PROXY_HEADERS = (
        "X-Forwarded-For",
        "Forwarded",
        "X-Real-Ip",
        "CF-Connecting-IP",
        "Tailscale-Funnel-Request",
        "Tailscale-User-Login",
    )

    def _is_loopback(self) -> bool:
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        # Reverse proxies (Tailscale Funnel / Cloudflare Tunnel) connect from 127.0.0.1
        # and attach forwarding headers; never trust proxied requests as loopback.
        return not any(self.headers.get(h) for h in self._PROXY_HEADERS)

    def _authorized_notify(self) -> bool:
        if NOTIFY_SECRET:
            return hmac.compare_digest(self.headers.get("X-Notify-Secret", ""), NOTIFY_SECRET)
        if REQUIRE_NOTIFY_SECRET:
            return False
        return self._is_loopback()

    def _authorized_alexa(self, data: dict[str, Any]) -> bool:
        if not ALEXA_SKILL_ID:
            return not REQUIRE_ALEXA_SKILL_ID
        app_id = (
            data.get("session", {}).get("application", {}).get("applicationId")
            or data.get("context", {}).get("System", {}).get("application", {}).get("applicationId")
            or ""
        )
        return hmac.compare_digest(str(app_id), ALEXA_SKILL_ID)

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        route = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if route == "/health":
            # Public/proxied callers receive minimal liveness info only; full diagnostics
            # require loopback or NOTIFY_SECRET so project names and internals stay private.
            if not self._authorized_notify():
                self._send_json(200, {"ok": True})
                return
            active = get_backend(DEFAULT_BACKEND)
            projects = _list_all_projects(active)
            shared = load_shared_notifier_config()
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": "1.7.3",
                    "backend": active.health_info(),
                    "supported_backends": sorted(BACKEND_CLASSES.keys()),
                    "locale_default": BRIDGE_LOCALE,
                    "supported_locales": sorted(SUPPORTED_ALEXA_LOCALES.keys()),
                    "voicemonkey_configured": bool(VOICEMONKEY_TOKEN and VOICEMONKEY_DEVICE),
                    "voicemonkey_api_version": VOICEMONKEY_API_VERSION,
                    "auto_heal_on_error": AUTO_HEAL_ON_ERROR,
                    "verify_alexa_signature": VERIFY_ALEXA_SIGNATURE,
                    "require_skill_id": REQUIRE_ALEXA_SKILL_ID,
                    "cryptography_available": HAS_CRYPTOGRAPHY,
                    "skill_id_configured": bool(ALEXA_SKILL_ID),
                    "sandbox_enabled": True,
                    "sandbox_mode": get_sandbox_config()["mode"],
                    "sandbox_docker_image": get_sandbox_config()["dockerImage"],
                    "max_concurrent_tasks": MAX_CONCURRENT_TASKS,
                    "active_tasks": TASK_SCHEDULER.active_count(),
                    "queued_tasks": TASK_SCHEDULER.queued_count(),
                    "tasks_stats": TASK_STORE.stats(),
                    "sse_subscribers": EVENT_BUS.subscriber_count(),
                    "notifier_enabled": shared.get("enabled", True),
                    "projects_mapped": sorted(projects.keys()),
                    "projects_base_dir_configured": bool(PROJECTS_BASE_DIR),
                },
            )
            return

        if route in ("/ui", "/ui/"):
            if not self._authorized_notify():
                self._send_json(403, {"error": "Forbidden"})
                return
            if not UI_INDEX_PATH.is_file():
                self._send_json(404, {"error": "UI not found"})
                return
            html = UI_INDEX_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return

        if route == "/events":
            self._handle_sse_events()
            return

        if route == "/settings":
            if not self._authorized_notify():
                self._send_json(403, {"error": "Forbidden"})
                return
            sc = get_sandbox_config()
            dk = get_docker_status()
            self._send_json(
                200,
                {
                    "ok": True,
                    "sandboxMode": sc["mode"],
                    "sandboxDockerImage": sc["dockerImage"],
                    "sandboxDockerCpus": sc["dockerCpus"],
                    "sandboxDockerMemoryGb": sc["dockerMemoryGb"],
                    "hostCpuCount": os.cpu_count() or 1,
                    "dockerInstalled": dk["installed"],
                    "dockerRunning": dk["running"],
                    "dockerVersion": dk["version"],
                },
            )
            return

        if route == "/tasks":
            if not self._authorized_notify():
                self._send_json(403, {"error": "Forbidden"})
                return
            status = (qs.get("status") or [""])[0].strip().lower()
            project = (qs.get("project") or [""])[0].strip()
            limit_raw = (qs.get("limit") or ["100"])[0]
            try:
                limit = int(limit_raw)
            except ValueError:
                limit = 100
            self._send_json(
                200,
                {
                    "ok": True,
                    "tasks": TASK_STORE.list_tasks(status=status, project=project, limit=limit),
                    "stats": TASK_STORE.stats(),
                },
            )
            return

        m_task = re.match(r"^/tasks/(\d+)$", route)
        if m_task:
            if not self._authorized_notify():
                self._send_json(403, {"error": "Forbidden"})
                return
            task_obj = TASK_STORE.get_task(int(m_task.group(1)), include_log=True)
            if not task_obj:
                self._send_json(404, {"error": "Task not found"})
                return
            self._send_json(200, {"ok": True, "task": task_obj})
            return

        self._send_json(404, {"error": "Not found"})

    def _handle_sse_events(self) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub = EVENT_BUS.subscribe()
        try:
            init_payload = json.dumps({"stats": TASK_STORE.stats()}, ensure_ascii=False)
            self.wfile.write(f"event: connected\ndata: {init_payload}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    frame = sub.get(timeout=15.0)
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            EVENT_BUS.unsubscribe(sub)

    def do_POST(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        route = parsed_url.path
        try:
            raw_bytes, data = self._read_raw_and_json()
        except Exception as exc:
            self._send_json(400, {"error": f"Invalid JSON: {exc}"})
            return

        if route == "/alexa":
            self._handle_alexa(raw_bytes, data)
            return
        if route == "/notify":
            self._handle_notify(data)
            return
        if route == "/test-voice":
            self._handle_test_voice(data)
            return
        if route == "/tasks":
            self._handle_create_task_api(data)
            return
        if route == "/tasks/clear":
            self._handle_clear_tasks_api()
            return
        if route == "/settings":
            self._handle_update_settings_api(data)
            return
        m_cancel = re.match(r"^/tasks/(\d+)/cancel$", route)
        if m_cancel:
            self._handle_cancel_task_api(int(m_cancel.group(1)))
            return
        m_retry = re.match(r"^/tasks/(\d+)/retry$", route)
        if m_retry:
            self._handle_retry_task_api(int(m_retry.group(1)))
            return
        m_approve = re.match(r"^/tasks/(\d+)/approve$", route)
        if m_approve:
            self._handle_approve_task_api(int(m_approve.group(1)))
            return
        self._send_json(404, {"error": "Not found"})

    def _handle_create_task_api(self, data: dict[str, Any]) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        project_name = str(data.get("project", "")).strip()
        task_text = str(data.get("task", "")).strip()
        backend_override = str(data.get("backend", "")).strip().lower()
        if not project_name or not task_text:
            self._send_json(400, {"error": "Both 'project' and 'task' are required."})
            return
        if backend_override and backend_override not in BACKEND_CLASSES:
            self._send_json(400, {"error": f"Unsupported backend: {backend_override}"})
            return
        permission_profile = normalize_permission_profile(str(data.get("permissionProfile") or "trusted"))
        eff_be = backend_override or DEFAULT_BACKEND
        if permission_profile == "restricted":
            if eff_be == "antigravity":
                self._send_json(400, {"error": "Permission profile 'restricted' is not supported for the antigravity backend."})
                return
            allow_unsafe_host = os.environ.get("ALLOW_UNSAFE_RESTRICTED_HOST", "false").strip().lower() in ("1", "true", "yes", "on")
            if get_sandbox_config()["mode"] != "docker" and not allow_unsafe_host:
                self._send_json(400, {"error": "Permission profile 'restricted' requires SANDBOX_MODE=docker for real OS isolation."})
                return
        _, loc = load_locale(data.get("locale"), BRIDGE_LOCALE)
        task_id = self._start_task(
            project_name,
            task_text,
            loc,
            backend_override=backend_override,
            origin="api",
            permission_profile=permission_profile,
        )
        self._send_json(202, {"ok": True, "taskId": task_id, "task": TASK_STORE.get_task(task_id)})

    def _handle_approve_task_api(self, task_id: int) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        approved, won = TASK_STORE.approve_task_atomic(task_id)
        if not approved:
            self._send_json(404, {"error": "Task not found"})
            return
        if not won:
            self._send_json(409, {"error": "Task is not awaiting approval or was already approved.", "task": approved})
            return
        project_name = str(approved.get("project") or "")
        task_text = str(approved.get("task") or "")
        orig_backend = str(approved.get("backend") or "").strip().lower()
        be_override = orig_backend if orig_backend in BACKEND_CLASSES and orig_backend != DEFAULT_BACKEND else ""
        origin = str(approved.get("origin") or "api")
        _, loc = load_locale(BRIDGE_LOCALE, BRIDGE_LOCALE)
        if origin.endswith(":create"):
            TASK_SCHEDULER.submit(
                task_id,
                project_name,
                lambda: dispatch_create_project(project_name, task_text, loc, be_override, task_id, origin),
            )
        else:
            TASK_SCHEDULER.submit(
                task_id,
                project_name,
                lambda: dispatch_task(project_name, task_text, loc, be_override, task_id, origin),
            )
        self._send_json(200, {"ok": True, "task": approved})

    def _handle_update_settings_api(self, data: dict[str, Any]) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        req_mode = str(data.get("sandboxMode", "")).strip().lower()
        req_image = data.get("sandboxDockerImage")
        if req_mode and req_mode not in ("host", "docker"):
            self._send_json(400, {"error": "sandboxMode must be 'host' or 'docker'."})
            return

        dk = get_docker_status()
        if req_mode == "docker" and not dk["running"]:
            self._send_json(
                409,
                {
                    "ok": False,
                    "error": "Docker Desktop is not running." if dk["installed"] else "Docker CLI is not installed.",
                    "dockerInstalled": dk["installed"],
                    "dockerRunning": False,
                },
            )
            return

        updated = set_sandbox_config(
            mode=req_mode or None,
            docker_image=str(req_image).strip() if req_image is not None and str(req_image).strip() else None,
            docker_cpus=data.get("sandboxDockerCpus"),
            docker_memory_gb=data.get("sandboxDockerMemoryGb"),
        )
        cfg = load_json_file(BRIDGE_CONFIG_PATH)
        cfg["sandboxMode"] = updated["mode"]
        cfg["sandboxDockerImage"] = updated["dockerImage"]
        cfg["sandboxDockerCpus"] = updated["dockerCpus"]
        cfg["sandboxDockerMemoryGb"] = updated["dockerMemoryGb"]
        _save_json_file(BRIDGE_CONFIG_PATH, cfg)

        payload = {
            "sandboxMode": updated["mode"],
            "sandboxDockerImage": updated["dockerImage"],
            "sandboxDockerCpus": updated["dockerCpus"],
            "sandboxDockerMemoryGb": updated["dockerMemoryGb"],
            "hostCpuCount": os.cpu_count() or 1,
            "dockerInstalled": dk["installed"],
            "dockerRunning": dk["running"],
            "dockerVersion": dk["version"],
        }
        EVENT_BUS.publish("settings.updated", payload)
        self._send_json(200, {"ok": True, **payload})

    def _handle_clear_tasks_api(self) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        result = TASK_STORE.clear_finished_tasks()
        self._send_json(200, {"ok": True, **result})

    def _handle_retry_task_api(self, task_id: int) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        # Validate task existence/state BEFORE claiming Idempotency-Key so 404/409 never trap the key in_flight.
        orig = TASK_STORE.get_task(task_id)
        if not orig:
            self._send_json(404, {"error": "Task not found"})
            return
        if orig.get("status") in ("queued", "running"):
            self._send_json(409, {"error": "Task is already active."})
            return
        idem_key = str(self.headers.get("Idempotency-Key") or "").strip()
        scoped_key = f"retry:{task_id}:{idem_key}" if idem_key else ""
        if scoped_key:
            claim_state, cached_json = TASK_STORE.claim_request_id(scoped_key, ttl_seconds=300.0)
            if claim_state == "cached":
                body = json.loads(cached_json)
                body["replayed"] = True
                self._send_json(200, body)
                return
            if claim_state == "in_flight":
                self._send_json(409, {"error": "Duplicate retry request."})
                return
        project_name = str(orig.get("project") or "").strip()
        task_text = str(orig.get("task") or "").strip()
        orig_backend = str(orig.get("backend") or "").strip().lower()
        orig_profile = normalize_permission_profile(str(orig.get("permissionProfile") or "trusted"))
        be_override = orig_backend if orig_backend in BACKEND_CLASSES and orig_backend != DEFAULT_BACKEND else ""
        _, loc = load_locale(BRIDGE_LOCALE, BRIDGE_LOCALE)
        new_id = self._start_task(
            project_name,
            task_text,
            loc,
            backend_override=be_override,
            origin=f"retry:#{task_id}",
            permission_profile=orig_profile,
        )
        resp_body = {"ok": True, "taskId": new_id, "task": TASK_STORE.get_task(new_id)}
        if scoped_key:
            TASK_STORE.attach_request_task(scoped_key, new_id)
            TASK_STORE.store_request_response(scoped_key, resp_body, ttl_seconds=300.0)
        self._send_json(202, resp_body)

    def _handle_cancel_task_api(self, task_id: int) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        TASK_SCHEDULER.cancel_pending(task_id)
        task_obj = TASK_STORE.request_cancel(task_id)
        if not task_obj:
            self._send_json(404, {"error": "Task not found"})
            return
        self._send_json(200, {"ok": True, "task": task_obj})

    def _start_task(
        self,
        project_name: str,
        task_text: str,
        locale_data: dict[str, Any],
        backend_override: str = "",
        origin: str = "alexa",
        permission_profile: str = "",
    ) -> int:
        default_prof = ALEXA_DEFAULT_PERMISSION_PROFILE if origin == "alexa" else "trusted"
        profile = normalize_permission_profile(permission_profile or default_prof)
        created = TASK_STORE.create_task(
            backend=backend_override or DEFAULT_BACKEND,
            project=project_name,
            task_text=task_text,
            origin=origin,
            permission_profile=profile,
        )
        task_id = int(created["id"])
        active_rid = getattr(self, "_active_alexa_req_id", "")
        if origin == "alexa" and active_rid:
            TASK_STORE.attach_request_task(active_rid, task_id)
        # Hold manual_approval tasks in queued until explicitly approved via POST /tasks/<id>/approve.
        if profile != "manual_approval":
            TASK_SCHEDULER.submit(
                task_id,
                project_name,
                lambda: dispatch_task(project_name, task_text, locale_data, backend_override, task_id, origin),
            )
        return task_id

    def _start_create(
        self,
        project_name: str,
        task_text: str,
        locale_data: dict[str, Any],
        backend_override: str = "",
        origin: str = "alexa",
        permission_profile: str = "",
    ) -> int:
        default_prof = ALEXA_DEFAULT_PERMISSION_PROFILE if origin.startswith("alexa") else "trusted"
        profile = normalize_permission_profile(permission_profile or default_prof)
        task_origin = f"{origin}:create" if not origin.endswith(":create") else origin
        created = TASK_STORE.create_task(
            backend=backend_override or DEFAULT_BACKEND,
            project=project_name,
            task_text=task_text or "(create project)",
            origin=task_origin,
            permission_profile=profile,
        )
        task_id = int(created["id"])
        active_rid = getattr(self, "_active_alexa_req_id", "")
        if origin.startswith("alexa") and active_rid:
            TASK_STORE.attach_request_task(active_rid, task_id)
        # Enforce the same manual_approval gate as _start_task() on project creation too.
        if profile != "manual_approval":
            TASK_SCHEDULER.submit(
                task_id,
                project_name,
                lambda: dispatch_create_project(project_name, task_text, locale_data, backend_override, task_id, task_origin),
            )
        return task_id

    def _starting_speech(
        self,
        project_name: str,
        loc: dict[str, Any],
        backend_override: str,
        task_id: int | None = None,
    ) -> str:
        return _format_starting_speech_helper(
            project_name, loc, backend_override, display_name_fn=display_project_name, task_id=task_id
        )

    def _format_status_speech(self, task_obj: dict[str, Any], loc: dict[str, Any]) -> str:
        return _format_status_speech_helper(task_obj, loc, display_name_fn=display_project_name)

    def _handle_alexa(self, raw_bytes: bytes, data: dict[str, Any]) -> None:
        if VERIFY_ALEXA_SIGNATURE:
            try:
                verify_alexa_request(raw_bytes, self.headers, data)
            except AlexaVerificationError as exc:
                log.warning("Rejected unverified Alexa request: %s", exc)
                self._send_json(400, {"error": "Invalid Alexa request signature"})
                return

        if not self._authorized_alexa(data):
            log.warning("Rejected Alexa request with invalid applicationId.")
            self._send_json(403, {"error": "Forbidden"})
            return

        req = data.get("request", {}) or {}
        req_id = str(req.get("requestId") or "").strip()
        if VERIFY_ALEXA_SIGNATURE and not req_id:
            log.warning("Rejected Alexa request missing requestId.")
            self._send_json(400, {"error": "Missing Alexa requestId"})
            return
        if req_id:
            claim_state, cached_json = TASK_STORE.claim_request_id(req_id, ttl_seconds=300.0)
            if claim_state == "cached":
                log.info("Replaying cached Alexa response for requestId=%s", req_id)
                self._send_json(200, json.loads(cached_json))
                return
            if claim_state == "in_flight":
                rec = TASK_STORE.get_request_record(req_id)
                if rec and rec.get("taskId") is not None:
                    linked = TASK_STORE.get_task(int(rec["taskId"]))
                    if linked:
                        _, rec_loc = load_locale(req.get("locale"), BRIDGE_LOCALE)
                        rec_card = str(rec_loc.get("card_title", "Alexa Agent Bridge"))
                        rec_speech = self._format_status_speech(linked, rec_loc)
                        rec_body = build_alexa_response(rec_speech, end_session=True, card_title=rec_card)
                        TASK_STORE.store_request_response(req_id, rec_body, ttl_seconds=300.0)
                        log.info("Recovered in-flight Alexa requestId=%s -> task_id=%s", req_id, linked["id"])
                        self._send_json(200, rec_body)
                        return
                log.warning("Rejected duplicate in-flight Alexa requestId=%s", req_id)
                self._send_json(400, {"error": "Duplicate Alexa requestId"})
                return

        self._active_alexa_req_id = req_id

        req_type = str(req.get("type", ""))
        locale_code, loc = load_locale(req.get("locale"), BRIDGE_LOCALE)
        intent = req.get("intent", {}) if isinstance(req.get("intent"), dict) else {}
        intent_name = str(intent.get("name", ""))
        card_title = str(loc.get("card_title", "Alexa Agent Bridge"))
        log.info("Alexa request: locale=%s type=%s intent=%s", locale_code, req_type, intent_name or "(none)")

        if req_type == "LaunchRequest":
            self._send_json(
                200,
                build_alexa_response(
                    t(loc, "ask_protocol"),
                    end_session=False,
                    card_title=card_title,
                    reprompt=t(loc, "ask_protocol"),
                    session_attributes={"stage": "awaiting_project"},
                ),
            )
            return

        if req_type == "SessionEndedRequest":
            log.info("SessionEndedRequest reason=%s error=%s", req.get("reason", "UNKNOWN"), req.get("error") or "(none)")
            self._send_json(200, build_alexa_response("", end_session=True, card_title=card_title))
            return

        if req_type != "IntentRequest":
            self._send_json(200, build_alexa_response(t(loc, "repeat"), end_session=True, card_title=card_title))
            return

        slots = intent.get("slots", {}) or {}
        session_attrs = data.get("session", {}).get("attributes", {}) or {}
        pending_create = session_attrs.get("pendingCreate")
        stage = str(session_attrs.get("stage", "")).strip()
        selected_project = str(session_attrs.get("selectedProject", "")).strip()
        selected_backend = str(session_attrs.get("selectedBackend", "")).strip().lower()

        overrides = load_bridge_projects()
        active_backend = get_backend(selected_backend or DEFAULT_BACKEND)
        projects_map = _list_all_projects(active_backend)

        if intent_name == "SelectProtocolIntent":
            spoken_agent = str((slots.get("agent", {}) or {}).get("value", "") or "").strip()
            slot_backend = resolve_agent_alias(spoken_agent, loc) if spoken_agent else ""
            spoken_proj_raw = str((slots.get("project", {}) or {}).get("value", "") or "").strip()

            # Alexa often routes the free-form order into SelectProtocolIntent during stage="awaiting_order".
            if stage == "awaiting_order" and selected_project:
                order_backend, cleaned_order = extract_agent_override(spoken_proj_raw, loc)
                eff_backend = slot_backend or order_backend or selected_backend
                final_order = cleaned_order if order_backend else spoken_proj_raw
                if not final_order.strip():
                    self._send_json(
                        200,
                        build_alexa_response(
                            t(loc, "repeat"),
                            end_session=False,
                            card_title=card_title,
                            reprompt=t(loc, "ask_order"),
                            session_attributes=session_attrs,
                        ),
                    )
                    return
                log.info(
                    "Alexa 2-step order (SelectProtocolIntent) -> backend='%s' project='%s' task='%s'",
                    eff_backend or DEFAULT_BACKEND,
                    selected_project,
                    final_order,
                )
                task_id = self._start_task(selected_project, final_order.strip(), loc, backend_override=eff_backend)
                self._send_json(
                    200,
                    build_alexa_response(
                        self._starting_speech(selected_project, loc, eff_backend, task_id=task_id),
                        end_session=True,
                        card_title=card_title,
                    ),
                )
                return

            extracted_backend, spoken_proj = extract_agent_override(spoken_proj_raw, loc)
            chosen_backend = slot_backend or extracted_backend or ""
            if chosen_backend:
                projects_map = _list_all_projects(get_backend(chosen_backend))

            if not spoken_proj:
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "repeat"),
                        end_session=False,
                        card_title=card_title,
                        reprompt=t(loc, "ask_protocol"),
                        session_attributes={"stage": "awaiting_project", "selectedBackend": chosen_backend},
                    ),
                )
                return

            matched = _match_project_alias(spoken_proj, projects_map, cutoff=0.62)
            if not matched:
                log.info("Unknown protocol spoken -> '%s' (backend='%s')", spoken_proj, chosen_backend or DEFAULT_BACKEND)
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "unknown_protocol_create"),
                        end_session=False,
                        card_title=card_title,
                        reprompt=t(loc, "unknown_protocol_create"),
                        session_attributes={
                            "pendingCreate": {"name": spoken_proj, "task": "", "backend": chosen_backend}
                        },
                    ),
                )
                return

            log.info(
                "Alexa selected protocol -> '%s' (matched='%s', backend='%s')",
                spoken_proj,
                matched,
                chosen_backend or DEFAULT_BACKEND,
            )
            self._send_json(
                200,
                build_alexa_response(
                    t(loc, "ask_order"),
                    end_session=False,
                    card_title=card_title,
                    reprompt=t(loc, "ask_order"),
                    session_attributes={
                        "stage": "awaiting_order",
                        "selectedProject": matched,
                        "selectedBackend": chosen_backend,
                    },
                ),
            )
            return

        if intent_name == "AMAZON.YesIntent" and isinstance(pending_create, dict):
            new_name = str(pending_create.get("name", "")).strip()
            new_task = str(pending_create.get("task", "")).strip()
            create_backend = str(pending_create.get("backend", "")).strip().lower()
            if new_name:
                self._start_create(new_name, new_task, loc, backend_override=create_backend)
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "creating", name=display_project_name(new_name)),
                        end_session=True,
                        card_title=card_title,
                    ),
                )
                return

        if (intent_name == "AMAZON.NoIntent" and isinstance(pending_create, dict)) or intent_name in (
            "AMAZON.StopIntent",
            "AMAZON.CancelIntent",
        ):
            self._send_json(200, build_alexa_response(t(loc, "goodbye"), end_session=True, card_title=card_title))
            return

        if intent_name == "StatusIntent":
            raw_tid = str((slots.get("task_id", {}) or {}).get("value", "") or "").strip()
            spoken_agent = str((slots.get("agent", {}) or {}).get("value", "") or "").strip()
            slot_backend = resolve_agent_alias(spoken_agent, loc) if spoken_agent else ""
            spoken_proj_raw = str((slots.get("project", {}) or {}).get("value", "") or "").strip()
            log.info("Alexa StatusIntent slots=%s stage=%s selected=%s", slots, stage, selected_project)

            # During 2-step awaiting_order, Alexa often misclassifies free-form orders into StatusIntent.
            if stage == "awaiting_order" and selected_project and not raw_tid.isdigit() and spoken_proj_raw:
                ext_backend, clean_proj = extract_agent_override(spoken_proj_raw, loc)
                eff_be = slot_backend or ext_backend or selected_backend
                check_map = _list_all_projects(get_backend(eff_be)) if eff_be else projects_map
                if normalize_key(clean_proj) not in check_map:
                    final_order = clean_proj if ext_backend else spoken_proj_raw
                    log.info(
                        "Alexa 2-step order rescued from StatusIntent -> backend='%s' project='%s' task='%s'",
                        eff_be or DEFAULT_BACKEND,
                        selected_project,
                        final_order,
                    )
                    task_id = self._start_task(selected_project, final_order.strip(), loc, backend_override=eff_be)
                    self._send_json(
                        200,
                        build_alexa_response(
                            self._starting_speech(selected_project, loc, eff_be, task_id=task_id),
                            end_session=True,
                            card_title=card_title,
                        ),
                    )
                    return

            if raw_tid.isdigit():
                task_obj = TASK_STORE.get_task(int(raw_tid))
                speech = self._format_status_speech(task_obj, loc) if task_obj else t(loc, "status_not_found")
                self._send_json(200, build_alexa_response(speech, end_session=True, card_title=card_title))
                return

            if spoken_proj_raw:
                ext_backend, clean_proj = extract_agent_override(spoken_proj_raw, loc)
                eff_be = slot_backend or ext_backend
                if eff_be:
                    projects_map = _list_all_projects(get_backend(eff_be))
                matched = _match_project_alias(clean_proj, projects_map, cutoff=0.62) or clean_proj
                task_obj = TASK_STORE.get_latest_for_project(matched, backend=eff_be)
                speech = self._format_status_speech(task_obj, loc) if task_obj else t(loc, "status_not_found")
                self._send_json(200, build_alexa_response(speech, end_session=True, card_title=card_title))
                return

            running = TASK_STORE.list_tasks(status="running", limit=5)
            if running:
                latest = running[0]
                spoken_proj = display_project_name(str(latest.get("project") or "")) or "default"
                speech = t(loc, "status_running", count=len(running), id=latest["id"], project=spoken_proj)
            else:
                recent = TASK_STORE.list_tasks(limit=1)
                speech = self._format_status_speech(recent[0], loc) if recent else t(loc, "status_none")
            self._send_json(200, build_alexa_response(speech, end_session=True, card_title=card_title))
            return

        if intent_name == "CancelTaskIntent":
            raw_tid = str((slots.get("task_id", {}) or {}).get("value", "") or "").strip()
            spoken_agent = str((slots.get("agent", {}) or {}).get("value", "") or "").strip()
            slot_backend = resolve_agent_alias(spoken_agent, loc) if spoken_agent else ""
            spoken_proj_raw = str((slots.get("project", {}) or {}).get("value", "") or "").strip()
            log.info("Alexa CancelTaskIntent slots=%s stage=%s selected=%s", slots, stage, selected_project)

            # During 2-step awaiting_order, rescue misclassified free-form orders from CancelTaskIntent too.
            if stage == "awaiting_order" and selected_project and not raw_tid.isdigit() and spoken_proj_raw:
                ext_backend, clean_proj = extract_agent_override(spoken_proj_raw, loc)
                eff_be = slot_backend or ext_backend or selected_backend
                check_map = _list_all_projects(get_backend(eff_be)) if eff_be else projects_map
                if normalize_key(clean_proj) not in check_map:
                    final_order = clean_proj if ext_backend else spoken_proj_raw
                    log.info(
                        "Alexa 2-step order rescued from CancelTaskIntent -> backend='%s' project='%s' task='%s'",
                        eff_be or DEFAULT_BACKEND,
                        selected_project,
                        final_order,
                    )
                    task_id = self._start_task(selected_project, final_order.strip(), loc, backend_override=eff_be)
                    self._send_json(
                        200,
                        build_alexa_response(
                            self._starting_speech(selected_project, loc, eff_be, task_id=task_id),
                            end_session=True,
                            card_title=card_title,
                        ),
                    )
                    return

            if raw_tid.isdigit():
                tid = int(raw_tid)
                target_task = TASK_STORE.get_task(tid)
                if target_task and target_task.get("status") in ("queued", "running"):
                    TASK_SCHEDULER.cancel_pending(tid)
                    TASK_STORE.request_cancel(tid)
                    spoken_proj = display_project_name(str(target_task.get("project") or "")) or "default"
                    speech = t(loc, "task_cancelled", id=tid, project=spoken_proj)
                else:
                    speech = t(loc, "cancel_not_found")
                self._send_json(200, build_alexa_response(speech, end_session=True, card_title=card_title))
                return

            if not spoken_proj_raw and selected_project:
                spoken_proj_raw = selected_project
            if spoken_proj_raw:
                ext_backend, clean_proj = extract_agent_override(spoken_proj_raw, loc)
                eff_be = slot_backend or ext_backend
                if eff_be:
                    projects_map = _list_all_projects(get_backend(eff_be))
                matched = _match_project_alias(clean_proj, projects_map, cutoff=0.62) or clean_proj
                target_task = TASK_STORE.get_latest_active_for_project(matched, backend=eff_be)
                if target_task:
                    tid = int(target_task["id"])
                    TASK_SCHEDULER.cancel_pending(tid)
                    TASK_STORE.request_cancel(tid)
                    spoken_proj = display_project_name(str(target_task.get("project") or "")) or "default"
                    speech = t(loc, "task_cancelled", id=tid, project=spoken_proj)
                else:
                    speech = t(loc, "cancel_not_found")
                self._send_json(200, build_alexa_response(speech, end_session=True, card_title=card_title))
                return

            self._send_json(200, build_alexa_response(t(loc, "cancel_not_found"), end_session=True, card_title=card_title))
            return

        if intent_name == "AMAZON.HelpIntent":
            self._send_json(200, build_alexa_response(t(loc, "help"), end_session=False, card_title=card_title))
            return

        command_slot = str((slots.get("command", {}) or {}).get("value", "") or "")
        project_slot = str((slots.get("project", {}) or {}).get("value", "") or "")
        task_slot = str((slots.get("task", {}) or {}).get("value", "") or "")
        raw_command = (task_slot or command_slot).strip()

        if not raw_command:
            self._send_json(
                200,
                build_alexa_response(t(loc, "repeat"), end_session=False, card_title=card_title),
            )
            return

        is_create = intent_name == "CreateProjectIntent"
        create_body = raw_command
        if not is_create:
            remainder = match_create_prefix(raw_command, loc)
            if remainder is not None:
                is_create = True
                create_body = remainder

        if is_create:
            create_backend, cleaned_create = extract_agent_override(create_body, loc)
            eff_create_backend = create_backend or selected_backend
            new_name, new_task = parse_create_command(cleaned_create if create_backend else create_body, loc)
            if not new_name:
                self._send_json(
                    200,
                    build_alexa_response(t(loc, "repeat"), end_session=False, card_title=card_title),
                )
                return
            log.info("Alexa create-project -> backend='%s' name='%s' task='%s'", eff_create_backend or DEFAULT_BACKEND, new_name, new_task)
            self._start_create(new_name, new_task, loc, backend_override=eff_create_backend)
            self._send_json(
                200,
                build_alexa_response(
                    t(loc, "creating", name=display_project_name(new_name)),
                    end_session=True,
                    card_title=card_title,
                ),
            )
            return

        spoken_agent_slot = str((slots.get("agent", {}) or {}).get("value", "") or "").strip()
        slot_backend = resolve_agent_alias(spoken_agent_slot, loc) if spoken_agent_slot else ""
        extracted_backend, cleaned_command = extract_agent_override(raw_command, loc)
        cmd_backend = slot_backend or extracted_backend
        eff_backend = cmd_backend or selected_backend
        effective_raw = cleaned_command if extracted_backend else raw_command
        if eff_backend:
            projects_map = _list_all_projects(get_backend(eff_backend))

        if stage == "awaiting_order" and selected_project:
            project_name = selected_project
            task_text = effective_raw
            log.info("Alexa 2-step order -> backend='%s' project='%s' task='%s'", eff_backend or DEFAULT_BACKEND, project_name, task_text)
        elif stage == "awaiting_project":
            matched = _match_project_alias(effective_raw, projects_map, cutoff=0.62)
            if matched:
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "ask_order"),
                        end_session=False,
                        card_title=card_title,
                        reprompt=t(loc, "ask_order"),
                        session_attributes={
                            "stage": "awaiting_order",
                            "selectedProject": matched,
                            "selectedBackend": eff_backend,
                        },
                    ),
                )
                return
            project_name, task_text = parse_command(
                effective_raw, list(projects_map.keys()), loc, DEFAULT_PROJECT_NAME, project_slot
            )
            if not project_name:
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "unknown_protocol_create"),
                        end_session=False,
                        card_title=card_title,
                        reprompt=t(loc, "unknown_protocol_create"),
                        session_attributes={
                            "pendingCreate": {"name": effective_raw, "task": "", "backend": eff_backend}
                        },
                    ),
                )
                return
        else:
            project_name, task_text = parse_command(
                effective_raw, list(projects_map.keys()), loc, DEFAULT_PROJECT_NAME, project_slot
            )
            if project_name and not task_text and _match_project_alias(project_name, projects_map, cutoff=0.78):
                matched = _match_project_alias(project_name, projects_map, cutoff=0.78)
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "ask_order"),
                        end_session=False,
                        card_title=card_title,
                        reprompt=t(loc, "ask_order"),
                        session_attributes={
                            "stage": "awaiting_order",
                            "selectedProject": matched,
                            "selectedBackend": eff_backend,
                        },
                    ),
                )
                return

        if project_name and projects_map:
            matched = _match_project_alias(project_name, projects_map, cutoff=0.78)
            if not matched and not DEFAULT_PROJECT_ID:
                self._send_json(
                    200,
                    build_alexa_response(
                        t(loc, "unknown_protocol_create"),
                        end_session=False,
                        card_title=card_title,
                        reprompt=t(loc, "unknown_protocol_create"),
                        session_attributes={
                            "pendingCreate": {"name": project_name, "task": task_text, "backend": eff_backend}
                        },
                    ),
                )
                return
            if matched:
                project_name = matched

        task_id = self._start_task(project_name, task_text, loc, backend_override=eff_backend)
        speech = self._starting_speech(project_name, loc, eff_backend, task_id=task_id)
        self._send_json(200, build_alexa_response(speech, end_session=True, card_title=card_title))

    def _handle_notify(self, data: dict[str, Any]) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        text = str(data.get("text", "")).strip()
        conv_id = str(data.get("conversationId", "")).strip()
        if not text:
            self._send_json(400, {"error": "Missing 'text' field"})
            return
        _mark_notified(conv_id)
        ok = speak_via_voicemonkey(text)
        self._send_json(200 if ok else 502, {"ok": ok})

    def _handle_test_voice(self, data: dict[str, Any]) -> None:
        if not self._authorized_notify():
            self._send_json(403, {"error": "Forbidden"})
            return
        _, loc = load_locale(data.get("locale"), BRIDGE_LOCALE)
        text = str(data.get("text", "")).strip() or t(loc, "test_voice")
        ok = speak_via_voicemonkey(text, force=True)
        self._send_json(200 if ok else 502, {"ok": ok, "text": text})


def main() -> None:
    lock = InstanceLock(BASE_DIR / ".server.lock")
    try:
        lock.acquire()
    except InstanceLockError as exc:
        log.error("%s", exc)
        sys.exit(2)

    try:
        interrupted, orphaned = TASK_STORE.reconcile_on_boot()
        if interrupted:
            log.warning("Marked %d leftover running task(s) as interrupted after restart.", interrupted)
        if orphaned:
            log.warning("Marked %d surviving PID task(s) as orphaned (cannot reattach stdout/stderr).", orphaned)
        queued = TASK_STORE.get_queued_tasks()
        if queued:
            _, default_loc = load_locale(BRIDGE_LOCALE, BRIDGE_LOCALE)
            for q_task in queued:
                qid = int(q_task["id"])
                q_proj = str(q_task.get("project") or "")
                q_text = str(q_task.get("task") or "")
                q_backend = str(q_task.get("backend") or "")
                q_origin = str(q_task.get("origin") or "alexa")
                be_override = q_backend if q_backend and q_backend != DEFAULT_BACKEND else ""
                TASK_SCHEDULER.submit(
                    qid,
                    q_proj,
                    lambda _p=q_proj, _t=q_text, _b=be_override, _id=qid, _o=q_origin: dispatch_task(
                        _p, _t, default_loc, _b, _id, _o
                    ),
                )
            log.info("Recovered %d queued task(s) after restart.", len(queued))
        backend = get_backend(DEFAULT_BACKEND)
        projects = _list_all_projects(backend)
        server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
        log.info(
            "Alexa Agent Bridge v1.7.3 listening on http://%s:%d (backend=%s, locale=%s, verify_sig=%s, require_skill_id=%s, max_concurrent=%d, sandbox=%s, ui=http://%s:%d/ui)",
            HOST,
            PORT,
            backend.name,
            BRIDGE_LOCALE,
            VERIFY_ALEXA_SIGNATURE,
            REQUIRE_ALEXA_SKILL_ID,
            MAX_CONCURRENT_TASKS,
            get_sandbox_config()["mode"],
            HOST,
            PORT,
        )
        if not VERIFY_ALEXA_SIGNATURE:
            log.warning("SECURITY WARNING: VERIFY_ALEXA_SIGNATURE=false — Alexa signature checks are DISABLED.")
        if not ALEXA_SKILL_ID:
            if REQUIRE_ALEXA_SKILL_ID:
                log.warning("SECURITY WARNING: ALEXA_SKILL_ID is empty and REQUIRE_ALEXA_SKILL_ID=true — /alexa will reject all requests (HTTP 403).")
            else:
                log.warning("SECURITY WARNING: ALEXA_SKILL_ID is empty — applicationId restriction is disabled.")
        log.info("Discovered projects (%d): %s", len(projects), sorted(projects.keys())[:30])
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            log.info("Shutting down...")
            server.server_close()
    finally:
        lock.release()


if __name__ == "__main__":
    main()
