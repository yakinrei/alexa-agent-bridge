"""Antigravity backend adapter (ConversationService + best-effort SQLite discovery)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from backends.base import AgentBackend, GENERIC_DIR_NAMES, TaskResult
from i18n import normalize_key
from sandbox import classify_error

log = logging.getLogger("alexa_bridge.antigravity")


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 20.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers}
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body else {}


class AntigravityBackend(AgentBackend):
    name = "antigravity"

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._env = env if env is not None else os.environ
        self.db_warning: str = ""

    @property
    def ls_address(self) -> str:
        return self._env.get("ANTIGRAVITY_LS_ADDRESS", "").strip()

    @property
    def csrf_token(self) -> str:
        return self._env.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()

    @property
    def model(self) -> str:
        return self._env.get("ANTIGRAVITY_MODEL", "flash").strip() or "flash"

    @property
    def summaries_db(self) -> Path:
        raw = self._env.get("ANTIGRAVITY_SUMMARIES_DB", "").strip()
        if raw:
            return Path(raw)
        return Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"

    @property
    def poll_interval(self) -> float:
        return float(self._env.get("POLL_INTERVAL_SECONDS", "5") or "5")

    @property
    def poll_timeout(self) -> float:
        return float(self._env.get("POLL_TIMEOUT_SECONDS", "604800") or "604800")

    def is_configured(self) -> bool:
        return bool(self.ls_address and self.csrf_token)

    def _discover_from_db(self) -> dict[str, str]:
        """Best-effort read-only discovery from Antigravity's internal SQLite index."""
        mapping: dict[str, str] = {}
        db_path = self.summaries_db
        if not db_path.is_file():
            self.db_warning = "summaries_db_not_found"
            return mapping

        con: sqlite3.Connection | None = None
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            cur = con.cursor()
            rows = cur.execute(
                """
                SELECT DISTINCT s.project_id, f.project, f.workspace
                FROM conversation_summaries s
                JOIN conversations_fts f ON s.conversation_id = f.conversation_id
                WHERE s.project_id IS NOT NULL
                  AND s.project_id != ''
                  AND s.project_id != 'outside-of-project'
                  AND (f.project != '' OR f.workspace != '')
                """
            ).fetchall()
            self.db_warning = ""
            for pid, proj_name, ws_name in rows:
                pid_s = str(pid).strip()
                if not pid_s:
                    continue
                for candidate in (proj_name, ws_name):
                    if isinstance(candidate, str) and candidate.strip():
                        norm = normalize_key(candidate)
                        if norm and norm not in GENERIC_DIR_NAMES and norm not in mapping:
                            mapping[norm] = pid_s
        except sqlite3.Error as exc:
            # Undocumented internal schema may change in future Antigravity versions.
            self.db_warning = f"summaries_db_error: {exc}"
            log.warning("Best-effort SQLite discovery failed (%s); falling back to config.json aliases.", exc)
        finally:
            if con is not None:
                con.close()
        return mapping

    def list_projects(self, project_overrides: dict[str, Any] | None = None) -> dict[str, str]:
        mapping = self._discover_from_db()
        if project_overrides:
            for name, val in project_overrides.items():
                if not isinstance(name, str):
                    continue
                norm = normalize_key(name)
                if not norm:
                    continue
                if isinstance(val, str) and val.strip():
                    mapping[norm] = val.strip()
                elif isinstance(val, dict):
                    pid = str(val.get("projectId", "")).strip()
                    if pid:
                        mapping[norm] = pid
        return mapping

    def call_service(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are not configured.")
        url = f"http://{self.ls_address}/product.v1.ConversationService/{method}"
        headers = {
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        try:
            return _http_post_json(url, payload, headers, timeout=20.0)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            log.error("ConversationService/%s HTTP %s: %s", method, exc.code, body[:400])
            raise RuntimeError(f"HTTP {exc.code}: {body[:200]}") from exc

    def run_task(
        self,
        project_name: str,
        target: str,
        task: str,
        prompt: str,
        tag_id: str,
        locale_data: dict[str, Any],
        is_notified: Callable[[str], bool],
        on_start: Callable[[int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        on_heartbeat: Callable[[], None] | None = None,
        permission_profile: str = "trusted",
    ) -> TaskResult:
        if (permission_profile or "trusted").strip().lower() == "restricted":
            return TaskResult(
                ok=False,
                error="Permission profile 'restricted' is not supported by the Antigravity desktop backend (no container/network isolation).",
                error_class="sandbox",
            )
        short_title = task if len(task) <= 60 else task[:57].rstrip() + "..."
        payload: dict[str, Any] = {
            "title": f"[Alexa] {short_title or project_name}",
            "model": self.model,
            "tags": ["alexa", tag_id],
            "prompt": [{"text": prompt}],
        }
        if target:
            payload["projectId"] = target
        else:
            log.warning("No projectId mapped for '%s'; creating conversation without projectId.", project_name)

        try:
            result = self.call_service("CreateConversation", payload)
            conv_id = str(result.get("conversation", {}).get("id", "")).strip()
            log.info("Created Antigravity conversation id=%s project='%s' projectId='%s'", conv_id, project_name, target)
        except Exception as exc:
            msg = str(exc)
            return TaskResult(ok=False, error=msg, error_class=classify_error(msg))

        if not conv_id:
            return TaskResult(ok=True, summary="")

        deadline = time.monotonic() + self.poll_timeout
        last_hb = time.monotonic()
        while time.monotonic() < deadline:
            if should_cancel and should_cancel():
                log.info("Stopped polling Antigravity conversation %s (cancelled locally).", conv_id)
                return TaskResult(ok=False, cancelled=True, error="Cancelled locally.", error_class="cancelled")
            time.sleep(self.poll_interval)
            if is_notified(tag_id) or is_notified(conv_id):
                log.info("Conversation %s already notified via /notify.", conv_id)
                return TaskResult(ok=True, already_notified=True)
            if on_heartbeat and (time.monotonic() - last_hb) >= 15.0:
                last_hb = time.monotonic()
                try:
                    on_heartbeat()
                except Exception:
                    pass
            try:
                state_resp = self.call_service("GetConversation", {"conversationId": conv_id})
                state = state_resp.get("state", {}) or {}
                if state.get("runState") == "RUN_STATE_IDLE":
                    summary = str(state.get("summary") or "").strip()
                    return TaskResult(ok=True, summary=summary)
            except Exception as exc:
                log.warning("Polling GetConversation(%s) failed: %s", conv_id, exc)

        log.warning("Timed out waiting for Antigravity conversation %s.", conv_id)
        return TaskResult(ok=False, error=f"Timed out after {int(self.poll_timeout)}s", error_class="timeout")

    def health_info(self) -> dict[str, Any]:
        info = super().health_info()
        if self.db_warning:
            info["discovery_warning"] = self.db_warning
        return info
