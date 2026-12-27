"""Common backend interface and helpers for multi-agent Alexa dispatch."""

from __future__ import annotations

import difflib
import logging
import os
import re
import shlex
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from i18n import normalize_key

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
    ) -> TaskResult:
        """Execute a task on the backend and return a TaskResult."""

    def health_info(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "configured": self.is_configured(),
        }


def run_cli_command(
    cmd: list[str],
    cwd: str | None,
    timeout: float,
    stdin_text: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a non-interactive CLI agent subprocess safely with UTF-8 decoding."""
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        cmd,
        cwd=cwd or None,
        input=stdin_text,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        shell=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""
