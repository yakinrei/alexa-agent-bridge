"""Claude Code CLI (claude -p) headless backend adapter."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from backends.base import AgentBackend, TaskCancelledError, TaskResult, discover_folders, parse_extra_args, run_cli_command
from i18n import normalize_key
from sandbox import SandboxViolationError, classify_error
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
        return float(self._env.get("CLI_TIMEOUT_SECONDS", "604800") or "604800")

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
        on_start: Callable[[int], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        on_heartbeat: Callable[[], None] | None = None,
        permission_profile: str = "trusted",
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
                allowed_base_dir=self.base_dir,
                on_start=on_start,
                should_cancel=should_cancel,
                on_heartbeat=on_heartbeat,
                permission_profile=permission_profile,
            )
        except TaskCancelledError:
            return TaskResult(ok=False, cancelled=True, error="Cancelled by user.", error_class="cancelled")
        except SandboxViolationError as exc:
            return TaskResult(ok=False, error=str(exc), error_class="sandbox")
        except subprocess.TimeoutExpired:
            return TaskResult(ok=False, error=f"claude timed out after {int(self.timeout)}s", error_class="timeout")
        except Exception as exc:
            return TaskResult(ok=False, error=str(exc), error_class=classify_error(str(exc)))

        if rc != 0:
            detail = (stderr or stdout).strip()
            log.error("[claude] Exit %s: %s", rc, detail[:300])
            err = f"claude exited with code {rc}: {detail[:160]}" if detail else f"claude exited with code {rc}"
            combined = "\n".join(x for x in (stdout.strip(), stderr.strip()) if x)
            return TaskResult(ok=False, error=err, error_class=classify_error(err), raw_output=combined)

        summary = summarize_for_speech(stdout, max_chars=280)
        return TaskResult(ok=True, summary=summary, raw_output=stdout)
