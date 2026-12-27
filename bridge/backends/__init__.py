"""Backend factory for Alexa Agent Bridge."""

from __future__ import annotations

import os
from typing import Mapping

from backends.antigravity import AntigravityBackend
from backends.base import AgentBackend
from backends.claude import ClaudeCodeBackend
from backends.codex import CodexBackend
from backends.dsh import DeepSeekHarnessBackend

BACKEND_CLASSES: dict[str, type[AgentBackend]] = {
    "antigravity": AntigravityBackend,
    "dsh": DeepSeekHarnessBackend,
    "claude": ClaudeCodeBackend,
    "codex": CodexBackend,
}


def get_backend(name: str | None = None, env: Mapping[str, str] | None = None) -> AgentBackend:
    """Instantiate a backend adapter by name (defaults to BACKEND env var or 'antigravity')."""
    source_env = dict(os.environ) if env is None else dict(env)
    key = (name or source_env.get("BACKEND", "antigravity")).strip().lower() or "antigravity"
    cls = BACKEND_CLASSES.get(key)
    if cls is None:
        supported = ", ".join(sorted(BACKEND_CLASSES.keys()))
        raise ValueError(f"Unsupported BACKEND '{key}'. Supported: {supported}")
    return cls(source_env)
