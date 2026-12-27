"""Claude Code CLI (claude -p) headless backend adapter."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from backends.base import AgentBackend, TaskResult, discover_folders, parse_extra_args, run_cli_command
from i18n import normalize_key
from speech import summarize_for_speech

log = logging.getLogger("alexa_bridge.claude")


class ClaudeCodeBackend(AgentBackend):
    name = "claude"

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._env = env if env is not None else os.environ

    @property
    def binary(self) -> str:
        return self._env.get("CLAUDE_BIN", "claude").strip() or "claude"

    @property
    def extra_args(self) -> list[str]:
        return parse_extra_args(self._env.get("CLAUDE_ARGS", ""))

    @property
    def base_dir(self) -> str:
        return self._env.get("PROJECTS_BASE_DIR", "").strip()

    @property
    def timeout(self) -> float:
        return float(self._env.get("CLI_TIMEOUT_SECONDS", "300") or "300")

    def is_configured(self) -> bool:
        return bool(shutil.which(self.binary) or Path(self.binary).is_file())

    def list_projects(self, project_overrides: dict[str, Any] | None = None) -> dict[str, str]:
        mapping = discover_folders(self.base_dir)
        if project_overrides:
            for name, val in project_overrides.items():
                norm = normalize_key(name)
                if not norm:
                    continue
                if isinstance(val, dict) and val.get("path"):
                    mapping[norm] = str(val["path"]).strip()
                elif isinstance(val, str) and Path(val).is_dir():
                    mapping[norm] = val.strip()
        return mapping

    def run_task(
        self,
        project_name: str,
        target: str,
        task: str,
        prompt: str,
        tag_id: str,
        locale_data: dict[str, Any],
        is_notified: Callable[[str], bool],
    ) -> TaskResult:
        exe = shutil.which(self.binary) or self.binary
        cmd = [exe, "-p", prompt, *self.extra_args]
        cwd = target if target and Path(target).is_dir() else (self.base_dir or None)
        log.info("[claude] Running in cwd=%s", cwd or "(default)")
        try:
            rc, stdout, stderr = run_cli_command(
                cmd,
                cwd=cwd,
                timeout=self.timeout,
                extra_env={"ALEXA_BRIDGE_ORIGIN": "1"},
            )
        except subprocess.TimeoutExpired:
            return TaskResult(ok=False, error=f"claude timed out after {int(self.timeout)}s")
        except Exception as exc:
            return TaskResult(ok=False, error=str(exc))

        if rc != 0:
            detail = (stderr or stdout).strip()[:300]
            log.error("[claude] Exit %s: %s", rc, detail)
            return TaskResult(ok=False, error=f"claude exited with code {rc}")

        summary = summarize_for_speech(stdout, max_chars=280)
        return TaskResult(ok=True, summary=summary, raw_output=stdout)
