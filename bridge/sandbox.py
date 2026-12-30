"""Pragmatic execution sandbox guardrails and error classification for CLI agents.

What this protects against (zero external deps):
- Working directory confinement: rejects sensitive OS/credential directories and,
  when PROJECTS_BASE_DIR is configured, enforces that CLI backends stay inside it.
- Bridge secret scrubbing: strips bridge-owned tokens/secrets from child agent
  environments so prompt-injected agents cannot read them via `env`.
- Structured error classification for observability and retry decisions.

Note: This is NOT an OS-level container/VM sandbox (Docker/Windows Sandbox).
CLI agents still execute with the host user's filesystem permissions for their
project toolchain; full container isolation is documented as a future option.
"""

from __future__ import annotations

import os
from pathlib import Path

# Bridge-owned credentials that child CLI agents should NEVER inherit.
# Provider keys needed by the CLIs themselves (e.g. ANTHROPIC_API_KEY, OPENAI_API_KEY,
# DEEPSEEK_API_KEY, QWEN*_API_KEY) are intentionally preserved.
SCRUBBED_ENV_KEYS = frozenset({
    "VOICEMONKEY_TOKEN",
    "VOICEMONKEY_DEVICE",
    "VOICEMONKEY_URL",
    "VOICEMONKEY_API_VERSION",
    "NOTIFY_SECRET",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_LS_ADDRESS",
    "ALEXA_SKILL_ID",
    "VERIFY_ALEXA_SIGNATURE",
})

# Sensitive home subdirectories that should never be used as a project cwd.
_BLOCKED_HOME_SUBDIRS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".alexa-agent-bridge",
)


class SandboxViolationError(ValueError):
    """Raised when a requested execution directory violates sandbox policy."""


def _is_same_or_child(path: Path, parent: Path) -> bool:
    try:
        return path == parent or parent in path.parents
    except ValueError:
        return False


def validate_project_cwd(cwd: str | None, allowed_base_dir: str = "") -> str | None:
    """Validate and resolve a working directory before spawning a CLI agent."""
    raw = (cwd or "").strip()
    if not raw:
        return None
    target = Path(raw).resolve()
    if not target.is_dir():
        raise SandboxViolationError(f"Project directory does not exist: {target}")

    # Never execute from a filesystem root (e.g. C:\ or /).
    if target == target.parent:
        raise SandboxViolationError(f"Refusing to run agent at filesystem root: {target}")

    # Block OS system directories.
    if os.name == "nt":
        win_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
        for blocked in (win_dir, Path(r"C:\Program Files").resolve(), Path(r"C:\Program Files (x86)").resolve()):
            if _is_same_or_child(target, blocked):
                raise SandboxViolationError(f"Refusing to run agent in system directory: {target}")
    else:
        for sys_dir in ("/etc", "/bin", "/sbin", "/usr", "/boot", "/dev", "/proc", "/sys"):
            p = Path(sys_dir)
            if p.exists() and _is_same_or_child(target, p.resolve()):
                raise SandboxViolationError(f"Refusing to run agent in system directory: {target}")

    # Block sensitive credential folders in the user's home directory.
    home = Path.home().resolve()
    for sub in _BLOCKED_HOME_SUBDIRS:
        if _is_same_or_child(target, (home / sub).resolve()):
            raise SandboxViolationError(f"Refusing to run agent in protected directory: {target}")

    # When PROJECTS_BASE_DIR is set, confine CLI cwd strictly inside it.
    base_raw = (allowed_base_dir or "").strip()
    if base_raw:
        base = Path(base_raw).resolve()
        if not _is_same_or_child(target, base):
            raise SandboxViolationError(f"Project directory escapes PROJECTS_BASE_DIR: {target}")

    return str(target)


def build_sanitized_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of os.environ with bridge-owned secrets removed."""
    env = {k: v for k, v in os.environ.items() if k not in SCRUBBED_ENV_KEYS}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if extra_env:
        env.update(extra_env)
    return env


def classify_error(error_msg: str, *, cancelled: bool = False) -> str:
    """Classify a task failure message into a structured category."""
    if cancelled:
        return "cancelled"
    s = (error_msg or "").strip().lower()
    if not s:
        return "agent_exit"
    if "sandbox" in s or "refusing to run" in s or "escapes projects_base_dir" in s:
        return "sandbox"
    if "cancel" in s:
        return "cancelled"
    if "interrupted" in s or "restarted" in s:
        return "interrupted"
    if "timed out" in s or "timeout" in s:
        return "timeout"
    if any(tok in s for tok in ("http 401", "http 403", "unauthorized", "forbidden", "missing_credential", "api_key")):
        return "auth"
    if any(tok in s for tok in ("10061", "connection refused", "urlopen error", "name or service", "dns", "unreachable", "network")):
        return "network"
    if any(tok in s for tok in ("not found", "not configured", "filenotfounderror", "no such file", "missing ")):
        return "config"
    return "agent_exit"
