"""Common backend interface and helpers for multi-agent Alexa dispatch."""

from __future__ import annotations

import difflib
import logging
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from i18n import normalize_key
from sandbox import (
    SandboxViolationError,
    build_sanitized_env,
    classify_error,
    get_docker_status,
    get_sandbox_config,
    validate_project_cwd,
    wrap_command_for_docker,
)

log = logging.getLogger("alexa_bridge.backends")

GENERIC_DIR_NAMES = {"downloads", "scratch", "desktop", "documentos", "documents", "temp", "tmp"}


def sanitize_folder_name(name: str) -> str:
    """Convert a spoken project name into a safe single directory segment."""
    normalized = normalize_key(name)
    cleaned = re.sub(r"[^a-z0-9\-_ ]+", "", normalized).strip()
    cleaned = re.sub(r"\s+", "-", cleaned).strip("-_.")
    return cleaned


def create_project_folder(base_dir: str, project_name: str) -> Path | None:
    """Create a project subdirectory safely inside base_dir when configured."""
    if not base_dir:
        return None
    folder_name = sanitize_folder_name(project_name)
    if not folder_name or folder_name in (".", ".."):
        raise ValueError(f"Invalid project folder name: '{project_name}'")
    base = Path(base_dir).resolve()
    target = (base / folder_name).resolve()
    if target == base or base not in target.parents:
        raise ValueError("Project path escapes PROJECTS_BASE_DIR.")
    target.mkdir(parents=True, exist_ok=True)
    return target


def discover_folders(base_dir: str) -> dict[str, str]:
    """Discover immediate subdirectories under PROJECTS_BASE_DIR as normalized_name -> path."""
    mapping: dict[str, str] = {}
    if not base_dir:
        return mapping
    base = Path(base_dir)
    if not base.is_dir():
        return mapping
    try:
        for child in base.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            norm = normalize_key(child.name)
            if norm and norm not in GENERIC_DIR_NAMES:
                mapping[norm] = str(child.resolve())
    except OSError as exc:
        log.warning("Could not scan PROJECTS_BASE_DIR %s: %s", base_dir, exc)
    return mapping


def parse_extra_args(raw: str) -> list[str]:
    """Split optional CLI args string from .env safely."""
    s = (raw or "").strip()
    if not s:
        return []
    try:
        return shlex.split(s, posix=(os.name != "nt"))
    except ValueError:
        return s.split()


@dataclass
class TaskResult:
    ok: bool
    summary: str = ""
    raw_output: str = ""
    error: str = ""
    error_class: str = ""
    cancelled: bool = False
    already_notified: bool = False


class AgentBackend(ABC):
    """Abstract adapter for an AI coding agent backend."""

    name: str = "base"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if this backend has minimum required configuration/binary."""

    @abstractmethod
    def list_projects(self, project_overrides: dict[str, Any] | None = None) -> dict[str, str]:
        """Return normalized project alias -> target identifier (projectId or folder path)."""

    def resolve_project(
        self,
        project_name: str,
        project_overrides: dict[str, Any] | None = None,
        cutoff: float = 0.78,
        default_target: str = "",
    ) -> str:
        """Resolve spoken project name against live projects with fuzzy matching."""
        mapping = self.list_projects(project_overrides)
        key = normalize_key(project_name)
        if not key:
            return default_target
        if key in mapping:
            return mapping[key]
        close = difflib.get_close_matches(key, mapping.keys(), n=1, cutoff=cutoff)
        if close:
            log.info("[%s] Fuzzy matched project '%s' -> '%s'", self.name, project_name, close[0])
            return mapping[close[0]]
        return default_target

    @abstractmethod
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
        """Execute a task on the backend and return a TaskResult."""

    def health_info(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "configured": self.is_configured(),
        }


class TaskCancelledError(RuntimeError):
    """Raised when a running CLI task is cancelled cooperatively."""


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a child process and its descendants safely across Windows & POSIX."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def run_cli_command(
    cmd: list[str],
    cwd: str | None,
    timeout: float,
    stdin_text: str | None = None,
    extra_env: dict[str, str] | None = None,
    allowed_base_dir: str = "",
    on_start: Callable[[int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    heartbeat_interval: float = 15.0,
    permission_profile: str = "trusted",
    task_id: int | None = None,
) -> tuple[int, str, str]:
    """Run a non-interactive CLI agent via Popen with sandbox checks, heartbeat, and real cancel."""
    is_restricted = (permission_profile or "trusted").strip().lower() == "restricted"
    safe_cwd = validate_project_cwd(cwd, allowed_base_dir=allowed_base_dir)
    if is_restricted and not safe_cwd:
        raise SandboxViolationError("Restricted permission profile requires a validated project directory.")
    sandbox_cfg = get_sandbox_config()
    allow_unsafe_host = os.environ.get("ALLOW_UNSAFE_RESTRICTED_HOST", "false").strip().lower() in ("1", "true", "yes", "on")
    if is_restricted and sandbox_cfg["mode"] != "docker" and not allow_unsafe_host:
        raise SandboxViolationError(
            "Permission profile 'restricted' requires SANDBOX_MODE=docker for real OS isolation."
        )
    env = build_sanitized_env(extra_env, restricted=is_restricted)
    eff_cmd = cmd
    if sandbox_cfg["mode"] == "docker":
        docker_status = get_docker_status()
        if not docker_status["running"]:
            raise SandboxViolationError(
                "Docker sandbox is enabled, but Docker Desktop is not running. Start Docker Desktop or switch back to Host mode in /ui."
            )
        net_mode = "none" if is_restricted else "bridge"
        eff_cmd = wrap_command_for_docker(cmd, safe_cwd, env, image=sandbox_cfg["dockerImage"], network_mode=net_mode, task_id=task_id)

    popen_kwargs: dict[str, Any] = {
        "cwd": safe_cwd,
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "shell": False,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(eff_cmd, **popen_kwargs)
    if on_start:
        try:
            on_start(int(proc.pid))
        except Exception:
            pass

    if stdin_text is not None and proc.stdin is not None:
        def _feed() -> None:
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except Exception:
                pass
        threading.Thread(target=_feed, daemon=True).start()

    out_buf: list[str] = []
    err_buf: list[str] = []

    def _drain(pipe: Any, target: list[str]) -> None:
        if pipe is None:
            return
        try:
            target.append(pipe.read())
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + float(timeout)
    last_hb = time.monotonic()

    while proc.poll() is None:
        if should_cancel and should_cancel():
            _terminate_process_tree(proc)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            raise TaskCancelledError("Task cancelled by user.")
        now_m = time.monotonic()
        if now_m >= deadline:
            _terminate_process_tree(proc)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            raise subprocess.TimeoutExpired(cmd, timeout)
        if on_heartbeat and (now_m - last_hb) >= heartbeat_interval:
            last_hb = now_m
            try:
                on_heartbeat()
            except Exception:
                pass
        time.sleep(0.4)

    t_out.join(timeout=5)
    t_err.join(timeout=5)
    return int(proc.returncode or 0), "".join(out_buf), "".join(err_buf)
