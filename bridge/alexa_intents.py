"""Alexa response formatting, alias matching, and spoken prompt helpers.

Extracted from server.py to keep HTTP/REST routing cleanly decoupled from voice formatting.
"""

from __future__ import annotations

import difflib
import logging
from typing import Any, Callable

from i18n import get_agent_display_name, normalize_key, t

log = logging.getLogger("alexa_bridge.alexa")


def build_alexa_response(
    speech: str,
    end_session: bool = True,
    card_title: str = "Alexa Agent Bridge",
    reprompt: str = "",
    session_attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "outputSpeech": {"type": "PlainText", "text": speech},
        "card": {"type": "Simple", "title": card_title, "content": speech},
        "shouldEndSession": end_session,
    }
    if not end_session and reprompt:
        resp["reprompt"] = {"outputSpeech": {"type": "PlainText", "text": reprompt}}
    body: dict[str, Any] = {"version": "1.0", "response": resp}
    if session_attributes is not None:
        body["sessionAttributes"] = session_attributes
    return body


def match_project_alias(raw_name: str, projects_map: dict[str, str], cutoff: float = 0.78) -> str:
    key = normalize_key(raw_name)
    if not key or not projects_map:
        return ""
    if key in projects_map:
        return key
    close = difflib.get_close_matches(key, projects_map.keys(), n=1, cutoff=cutoff)
    if close:
        log.info("Fuzzy matched project '%s' -> '%s'", raw_name, close[0])
        return close[0]
    return ""


def build_agent_prompt(
    task: str,
    project_name: str,
    tag_id: str,
    locale_data: dict[str, Any],
    backend_name: str,
    *,
    port: int,
    notify_secret: str,
) -> str:
    """Append a concise spoken-summary instruction in the user's locale."""
    summary_instr = str(locale_data.get("agent_summary_instruction", "")).strip()
    if backend_name == "antigravity":
        notify_url = f"http://127.0.0.1:{port}/notify"
        secret_note = " Include header X-Notify-Secret from NOTIFY_SECRET env." if notify_secret else ""
        return (
            f"{task}\n\n"
            f"[Origin: Alexa | Project: {project_name} | Tag: {tag_id}]\n"
            f"{summary_instr} POST JSON to {notify_url}{secret_note} with body "
            f'{{"conversationId": "{tag_id}", "project": "{project_name}", "text": "<summary>"}}.'
        )
    return f"{task}\n\n{summary_instr}"


def format_starting_speech(
    project_name: str,
    loc: dict[str, Any],
    backend_override: str,
    *,
    display_name_fn: Callable[[str], str],
    task_id: int | None = None,
) -> str:
    spoken = display_name_fn(project_name) if project_name else ""
    if backend_override:
        agent_label = get_agent_display_name(backend_override, loc)
        if spoken and loc.get("speech", {}).get("starting_agent"):
            base = t(loc, "starting_agent", name=spoken, agent=agent_label)
        elif not spoken and loc.get("speech", {}).get("starting_default_agent"):
            base = t(loc, "starting_default_agent", agent=agent_label)
        else:
            base = t(loc, "starting", name=spoken) if spoken else t(loc, "starting_default")
    else:
        base = t(loc, "starting", name=spoken) if spoken else t(loc, "starting_default")
    if task_id is not None and loc.get("speech", {}).get("task_id_suffix"):
        return f"{base} {t(loc, 'task_id_suffix', id=task_id)}".strip()
    return base


def format_status_speech(
    task_obj: dict[str, Any],
    loc: dict[str, Any],
    *,
    display_name_fn: Callable[[str], str],
) -> str:
    labels = loc.get("status_labels", {}) if isinstance(loc.get("status_labels"), dict) else {}
    raw_status = str(task_obj.get("status") or "")
    status_label = str(labels.get(raw_status) or raw_status)
    spoken_proj = display_name_fn(str(task_obj.get("project") or "")) or "default"
    detail = ""
    if raw_status == "done" and task_obj.get("summary"):
        detail = str(task_obj["summary"]).strip()
    elif raw_status == "failed" and task_obj.get("errorMessage"):
        detail = str(task_obj["errorMessage"]).strip()
    elif raw_status == "failed" and task_obj.get("errorClass"):
        detail = str(task_obj["errorClass"]).strip()
    return t(loc, "status_task", id=task_obj["id"], project=spoken_proj, status=status_label, detail=detail).strip()
