"""Pragmatic execution sandbox guardrails and error classification for CLI agents.

What this protects against (zero external deps):
- Working directory confinement: rejects sensitive OS/credential directories and,
  when PROJECTS_BASE_DIR is configured, enforces that CLI backends stay inside it.
- Bridge secret scrubbing: strips bridge-owned tokens/secrets from child agent
  environments so prompt-injected agents cannot read them via `env`.
- Structured error classification for observability and retry decisions.

Note: By default (`SANDBOX_MODE=host`), CLI agents execute with the host user's
filesystem permissions (zero Docker required). Optional OS container isolation
(`SANDBOX_MODE=docker`, toggleable in `/ui` or `bridge/config.json`) wraps CLI
agent execution inside `docker run --rm` mounting only the project folder.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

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

# Only explicit provider/runtime keys are forwarded into Docker containers.
ALLOWED_CONTAINER_ENV_KEYS = frozenset({
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "QWEN_API_KEY",
    "ALEXA_BRIDGE_ORIGIN",
    "PYTHONIOENCODING",
})

VALID_SANDBOX_MODES = ("host", "docker")
VALID_PERMISSION_PROFILES = ("trusted", "restricted", "manual_approval")
DEFAULT_DOCKER_IMAGE = "python:3.12-slim"
DEFAULT_DOCKER_CPUS = 2
DEFAULT_DOCKER_MEMORY_GB = 2


def normalize_permission_profile(value: str | None) -> str:
    """Normalize a task permission profile name, defaulting to 'trusted'."""
    norm = (value or "trusted").strip().lower().replace("-", "_")
    return norm if norm in VALID_PERMISSION_PROFILES else "trusted"


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


_cfg_lock = threading.Lock()
_runtime_sandbox_mode: str = (os.environ.get("SANDBOX_MODE", "host").strip().lower() or "host")
if _runtime_sandbox_mode not in VALID_SANDBOX_MODES:
    _runtime_sandbox_mode = "host"
_runtime_docker_image: str = os.environ.get("SANDBOX_DOCKER_IMAGE", DEFAULT_DOCKER_IMAGE).strip() or DEFAULT_DOCKER_IMAGE
_runtime_docker_cpus: int = _clamp_int(os.environ.get("SANDBOX_DOCKER_CPUS"), DEFAULT_DOCKER_CPUS, 1, 64)
_runtime_docker_memory_gb: int = _clamp_int(os.environ.get("SANDBOX_DOCKER_MEMORY_GB"), DEFAULT_DOCKER_MEMORY_GB, 1, 256)


def set_sandbox_config(
    mode: str | None = None,
    docker_image: str | None = None,
    docker_cpus: int | str | None = None,
    docker_memory_gb: int | str | None = None,
) -> dict[str, Any]:
    """Update runtime sandbox mode ('host' | 'docker'), image, CPU count, and RAM limit (GB)."""
    global _runtime_sandbox_mode, _runtime_docker_image, _runtime_docker_cpus, _runtime_docker_memory_gb
    with _cfg_lock:
        if mode is not None:
            norm = str(mode).strip().lower()
            if norm not in VALID_SANDBOX_MODES:
                raise ValueError(f"Invalid sandbox mode: {mode!r} (expected 'host' or 'docker')")
            _runtime_sandbox_mode = norm
        if docker_image is not None:
            cleaned = str(docker_image).strip()
            if cleaned:
                _runtime_docker_image = cleaned
        if docker_cpus is not None:
            _runtime_docker_cpus = _clamp_int(docker_cpus, _runtime_docker_cpus, 1, max(1, os.cpu_count() or 64))
        if docker_memory_gb is not None:
            _runtime_docker_memory_gb = _clamp_int(docker_memory_gb, _runtime_docker_memory_gb, 1, 256)
        return {
            "mode": _runtime_sandbox_mode,
            "dockerImage": _runtime_docker_image,
            "dockerCpus": _runtime_docker_cpus,
            "dockerMemoryGb": _runtime_docker_memory_gb,
        }


def get_sandbox_config() -> dict[str, Any]:
    with _cfg_lock:
        return {
            "mode": _runtime_sandbox_mode,
            "dockerImage": _runtime_docker_image,
            "dockerCpus": _runtime_docker_cpus,
            "dockerMemoryGb": _runtime_docker_memory_gb,
        }


def get_docker_status(timeout: float = 2.5) -> dict[str, Any]:
    """Check whether Docker CLI is installed and the daemon is reachable."""
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return {"installed": False, "running": False, "version": ""}
    try:
        res = subprocess.run(
            [docker_bin, "info", "--format", "{{.ServerVersion}}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ver = (res.stdout or "").strip()
        return {"installed": True, "running": res.returncode == 0 and bool(ver), "version": ver if res.returncode == 0 else ""}
    except Exception:
        return {"installed": True, "running": False, "version": ""}


def wrap_command_for_docker(
    cmd: list[str],
    cwd: str | None,
    env: dict[str, str],
    *,
    image: str | None = None,
    network_mode: str = "bridge",
    cpus: int | None = None,
    memory_gb: int | None = None,
    task_id: int | None = None,
) -> list[str]:
    """Wrap a CLI agent command to run inside an isolated Docker container.

    Mounts only `cwd` at `/workspace`, applies CPU/memory/PID caps, enforces
    network policy (`none` for restricted profile), drops all Linux capabilities,
    and refuses auto-mapping host UID 0 unless SANDBOX_ALLOW_ROOT=true.
    """
    if not cmd:
        raise SandboxViolationError("Cannot run empty command in Docker sandbox.")
    if not cwd:
        raise SandboxViolationError("Docker sandbox requires a validated project directory.")
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise SandboxViolationError("Docker sandbox enabled, but 'docker' CLI was not found.")
    cfg = get_sandbox_config()
    eff_image = (image or cfg["dockerImage"] or DEFAULT_DOCKER_IMAGE).strip()
    eff_net = network_mode if network_mode in ("none", "bridge") else "none"
    eff_cpus = _clamp_int(cpus if cpus is not None else cfg["dockerCpus"], DEFAULT_DOCKER_CPUS, 1, 64)
    eff_mem = _clamp_int(memory_gb if memory_gb is not None else cfg["dockerMemoryGb"], DEFAULT_DOCKER_MEMORY_GB, 1, 256)

    # Replace Windows host absolute binary paths (e.g. claude.exe) with bare CLI name for Linux containers.
    exe = cmd[0]
    if ("\\" in exe or "/" in exe) and os.path.isabs(exe):
        exe = Path(exe).stem if exe.lower().endswith((".exe", ".cmd", ".bat")) else Path(exe).name
    container_cmd = [exe, *cmd[1:]]

    wrapped = [
        docker_bin,
        "run",
        "--rm",
        "-i",
        f"--network={eff_net}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=256m",
        f"--cpus={eff_cpus}",
        f"--memory={eff_mem}g",
        "--pids-limit=256",
        "-v",
        f"{cwd}:/workspace",
        "-w",
        "/workspace",
    ]
    if task_id is not None:
        wrapped.extend(["--name", f"aab-task-{int(task_id)}", "--label", f"aab.task_id={int(task_id)}"])
    allow_root = os.environ.get("SANDBOX_ALLOW_ROOT", "false").strip().lower() in ("1", "true", "yes", "on")
    docker_user = os.environ.get("SANDBOX_DOCKER_USER", "").strip()
    if docker_user:
        if docker_user.split(":")[0] == "0" and not allow_root:
            raise SandboxViolationError("Refusing to run Docker sandbox as UID 0 (set SANDBOX_ALLOW_ROOT=true to override).")
        wrapped.extend(["--user", docker_user])
    elif os.name != "nt" and hasattr(os, "getuid") and hasattr(os, "getgid"):
        uid = os.getuid()
        if uid != 0:
            wrapped.extend(["--user", f"{uid}:{os.getgid()}"])
        # If host is root (uid == 0), omit --user so image's non-root USER node stays active.
    for key in sorted(ALLOWED_CONTAINER_ENV_KEYS):
        if key in env and env[key]:
            # Pass key name only so secret values never appear in process argv.
            wrapped.extend(["-e", key])
    wrapped.append(eff_image)
    wrapped.extend(container_cmd)
    return wrapped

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


# Minimal host environment allowlist when permission_profile == 'restricted'.
RESTRICTED_ENV_ALLOWLIST = frozenset({
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "PYTHONIOENCODING",
    "ALEXA_BRIDGE_ORIGIN",
})

_SECRET_REDACT_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{16,}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{16,}"),
)


def redact_secrets(text: str) -> str:
    """Scrub common API keys and bearer tokens from logs/summaries."""
    out = str(text or "")
    for pat in _SECRET_REDACT_PATTERNS:
        if "Bearer" in pat.pattern:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def build_sanitized_env(extra_env: dict[str, str] | None = None, *, restricted: bool = False) -> dict[str, str]:
    """Return a sanitized copy of os.environ with bridge-owned secrets removed.

    When restricted=True, builds the environment strictly from RESTRICTED_ENV_ALLOWLIST
    *after* merging extra_env so neither host secrets nor adapter extras can leak through.
    """
    merged = dict(os.environ)
    if extra_env:
        merged.update(extra_env)
    if restricted:
        env = {k: v for k, v in merged.items() if k.upper() in RESTRICTED_ENV_ALLOWLIST}
    else:
        env = {k: v for k, v in merged.items() if k not in SCRUBBED_ENV_KEYS}
    env.setdefault("PYTHONIOENCODING", "utf-8")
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
