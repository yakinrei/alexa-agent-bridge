"""Persistent SQLite task store, concurrency scheduler, and real-time SSE event bus.

Zero external dependencies (Python stdlib sqlite3 + threading).
Provides:
- Sequential numeric task IDs (#1, #2, ...)
- Durable statuses: queued | running | done | failed | cancelled
- Per-task execution log (output_log, capped at 64 KB tail)
- Long-task heartbeat (updated_at) supporting 7-day+ executions
- Structured error classification
- Cooperative cancellation via cancel_requested flag + stored OS PID
- Real concurrency control: MAX_CONCURRENT_TASKS globally + max 1 active task per project
- Restart recovery (leftover running/queued tasks marked interrupted on boot)
- Real-time pub/sub EventBus for Server-Sent Events (/events) and the monitoring UI (/ui)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import queue
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

from i18n import normalize_key

VALID_STATUSES = ("queued", "running", "done", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running")
MAX_OUTPUT_LOG_BYTES = 64 * 1024


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _get_pid_start_time(pid: int | None) -> float | None:
    """Return an OS process creation timestamp token for PID-reuse detection."""
    if not pid or int(pid) <= 0:
        return None
    pid_i = int(pid)
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid_i)
            if not handle:
                return None
            try:
                creation = wintypes.FILETIME()
                exit_t = wintypes.FILETIME()
                kernel_t = wintypes.FILETIME()
                user_t = wintypes.FILETIME()
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_t),
                    ctypes.byref(kernel_t),
                    ctypes.byref(user_t),
                ):
                    return None
                return float((creation.dwHighDateTime << 32) | creation.dwLowDateTime)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        stat_text = Path(f"/proc/{pid_i}/stat").read_text(encoding="utf-8", errors="ignore")
        after_comm = stat_text.rsplit(")", 1)[-1].split()
        # Field 22 (0-indexed 19 after ')') is starttime in clock ticks since boot.
        return float(after_comm[19]) if len(after_comm) > 19 else None
    except Exception:
        return None


def _is_pid_alive(pid: int | None) -> bool:
    """Return True if an OS process with the given PID currently exists and is running."""
    if not pid or int(pid) <= 0:
        return False
    pid_i = int(pid)
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited = 0x1000
            still_active = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(process_query_limited, False, pid_i)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == still_active
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid_i, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _truncate_log_tail(text: str, max_bytes: int = MAX_OUTPUT_LOG_BYTES) -> str:
    raw = str(text or "")
    encoded = raw.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return raw
    tail = encoded[-max_bytes:].decode("utf-8", errors="ignore")
    return "...[truncated]\n" + tail


class EventBus:
    """Thread-safe in-memory pub/sub bus for real-time SSE streaming."""

    def __init__(self, max_queue_size: int = 100) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[str]] = []
        self._max_queue_size = max_queue_size

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        frame = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(frame)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(frame)
                    except queue.Empty:
                        dead.append(q)
                    except queue.Full:
                        dead.append(q)
            for d in dead:
                if d in self._subscribers:
                    self._subscribers.remove(d)


class TaskScheduler:
    """Concurrency limiter enforcing global max parallel tasks and 1 active task per project."""

    def __init__(self, max_concurrent: int = 2) -> None:
        self.max_concurrent = max(1, int(max_concurrent or 1))
        self._lock = threading.Lock()
        self._pending: deque[tuple[int, str, Callable[[], None]]] = deque()
        self._active_ids: set[int] = set()
        self._active_projects: set[str] = set()

    def submit(self, task_id: int, project: str, runner: Callable[[], None]) -> bool:
        """Queue a task (ignoring duplicate task_ids); returns True if started immediately."""
        proj_key = normalize_key(project) or f"__task_{task_id}"
        with self._lock:
            if task_id in self._active_ids or any(tid == task_id for tid, _pk, _fn in self._pending):
                return False
            self._pending.append((task_id, proj_key, runner))
            started = self._pump_locked()
        return task_id in started

    def cancel_pending(self, task_id: int) -> bool:
        """Remove a queued (not yet started) task from the scheduler queue."""
        with self._lock:
            for idx, (tid, _pk, _fn) in enumerate(self._pending):
                if tid == task_id:
                    del self._pending[idx]
                    return True
        return False

    def active_count(self) -> int:
        with self._lock:
            return len(self._active_ids)

    def queued_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def _pump_locked(self) -> list[int]:
        started: list[int] = []
        if len(self._active_ids) >= self.max_concurrent or not self._pending:
            return started

        requeue: deque[tuple[int, str, Callable[[], None]]] = deque()
        while self._pending:
            tid, proj_key, runner = self._pending.popleft()
            if len(self._active_ids) < self.max_concurrent and proj_key not in self._active_projects:
                self._active_ids.add(tid)
                self._active_projects.add(proj_key)
                started.append(tid)
                threading.Thread(
                    target=self._run_wrapper,
                    args=(tid, proj_key, runner),
                    daemon=True,
                ).start()
            else:
                requeue.append((tid, proj_key, runner))
        self._pending = requeue
        return started

    def _run_wrapper(self, task_id: int, proj_key: str, runner: Callable[[], None]) -> None:
        try:
            runner()
        finally:
            with self._lock:
                self._active_ids.discard(task_id)
                self._active_projects.discard(proj_key)
                self._pump_locked()


class TaskStore:
    """SQLite-backed task ledger with WAL mode, log tail storage, and EventBus events."""

    def __init__(self, db_path: Path | str, event_bus: EventBus | None = None) -> None:
        self.db_path = Path(db_path)
        self.event_bus = event_bus or EventBus()
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    def _init_schema(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tasks (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tag_id TEXT NOT NULL DEFAULT '',
                        origin TEXT NOT NULL DEFAULT 'alexa',
                        backend TEXT NOT NULL,
                        project TEXT NOT NULL DEFAULT '',
                        project_norm TEXT NOT NULL DEFAULT '',
                        task_text TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'queued',
                        summary TEXT NOT NULL DEFAULT '',
                        error_class TEXT NOT NULL DEFAULT '',
                        error_message TEXT NOT NULL DEFAULT '',
                        output_log TEXT NOT NULL DEFAULT '',
                        permission_profile TEXT NOT NULL DEFAULT 'trusted',
                        pid INTEGER,
                        pid_started_at REAL,
                        cancel_requested INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        updated_at TEXT NOT NULL,
                        finished_at TEXT
                    )
                    """
                )
                # Seamless migration for existing v1.3 databases
                cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)").fetchall()}
                if "output_log" not in cols:
                    con.execute("ALTER TABLE tasks ADD COLUMN output_log TEXT NOT NULL DEFAULT ''")
                if "permission_profile" not in cols:
                    con.execute("ALTER TABLE tasks ADD COLUMN permission_profile TEXT NOT NULL DEFAULT 'trusted'")
                if "pid_started_at" not in cols:
                    con.execute("ALTER TABLE tasks ADD COLUMN pid_started_at REAL")
                con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
                con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_norm, id DESC)")
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS consumed_requests (
                        request_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL DEFAULT 'processing',
                        response_json TEXT NOT NULL DEFAULT '',
                        task_id INTEGER,
                        expires_at REAL NOT NULL
                    )
                    """
                )
                rcols = {r[1] for r in con.execute("PRAGMA table_info(consumed_requests)").fetchall()}
                if "status" not in rcols:
                    con.execute("ALTER TABLE consumed_requests ADD COLUMN status TEXT NOT NULL DEFAULT 'done'")
                if "response_json" not in rcols:
                    con.execute("ALTER TABLE consumed_requests ADD COLUMN response_json TEXT NOT NULL DEFAULT ''")
                if "task_id" not in rcols:
                    con.execute("ALTER TABLE consumed_requests ADD COLUMN task_id INTEGER")
                con.execute("CREATE INDEX IF NOT EXISTS idx_consumed_expires ON consumed_requests(expires_at)")
                con.commit()
            finally:
                con.close()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None, *, include_log: bool = False) -> dict[str, Any] | None:
        if row is None:
            return None
        out_log = row["output_log"] if "output_log" in row.keys() else ""
        data: dict[str, Any] = {
            "id": int(row["id"]),
            "tagId": row["tag_id"],
            "origin": row["origin"],
            "backend": row["backend"],
            "project": row["project"],
            "task": row["task_text"],
            "status": row["status"],
            "summary": row["summary"],
            "errorClass": row["error_class"],
            "errorMessage": row["error_message"],
            "hasLog": bool(out_log),
            "permissionProfile": row["permission_profile"] if "permission_profile" in row.keys() else "trusted",
            "pid": row["pid"],
            "cancelRequested": bool(row["cancel_requested"]),
            "createdAt": row["created_at"],
            "startedAt": row["started_at"],
            "updatedAt": row["updated_at"],
            "finishedAt": row["finished_at"],
        }
        if include_log:
            data["outputLog"] = out_log
        return data

    def _emit(self, event_type: str, task: dict[str, Any] | None) -> None:
        if task is not None:
            self.event_bus.publish(event_type, {"task": task, "stats": self.stats()})

    def create_task(
        self,
        *,
        backend: str,
        project: str,
        task_text: str,
        origin: str = "alexa",
        tag_id: str = "",
        permission_profile: str = "trusted",
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        proj_norm = normalize_key(project)
        profile = permission_profile if permission_profile in ("trusted", "restricted", "manual_approval") else "trusted"
        err_cls = "awaiting_approval" if profile == "manual_approval" else ""
        err_msg = "Awaiting manual approval before execution." if profile == "manual_approval" else ""
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    """
                    INSERT INTO tasks (tag_id, origin, backend, project, project_norm, task_text, status, error_class, error_message, permission_profile, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                    """,
                    (tag_id, origin, backend, project, proj_norm, task_text, err_cls, err_msg, profile, now, now),
                )
                task_id = int(cur.lastrowid)
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        assert task is not None
        self._emit("task.created", task)
        return task

    def mark_running(self, task_id: int, backend: str | None = None) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self._lock:
            con = self._connect()
            try:
                if backend:
                    con.execute(
                        "UPDATE tasks SET status='running', backend=?, started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?",
                        (backend, now, now, task_id),
                    )
                else:
                    con.execute(
                        "UPDATE tasks SET status='running', started_at=COALESCE(started_at, ?), updated_at=? WHERE id=?",
                        (now, now, task_id),
                    )
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        self._emit("task.updated", task)
        return task

    def set_pid(self, task_id: int, pid: int | None) -> None:
        now = _utc_now_iso()
        started_at = _get_pid_start_time(pid) if pid else None
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "UPDATE tasks SET pid=?, pid_started_at=?, updated_at=? WHERE id=?",
                    (pid, started_at, now, task_id),
                )
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        self._emit("task.updated", task)

    def heartbeat(self, task_id: int) -> None:
        now = _utc_now_iso()
        with self._lock:
            con = self._connect()
            try:
                con.execute("UPDATE tasks SET updated_at=? WHERE id=? AND status='running'", (now, task_id))
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        self._emit("task.updated", task)

    def request_cancel(self, task_id: int) -> dict[str, Any] | None:
        now = _utc_now_iso()
        with self._lock:
            con = self._connect()
            try:
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row is None:
                    return None
                cur_status = row["status"]
                if cur_status == "queued":
                    con.execute(
                        "UPDATE tasks SET cancel_requested=1, status='cancelled', error_class='cancelled', updated_at=?, finished_at=? WHERE id=?",
                        (now, now, task_id),
                    )
                    ev = "task.cancelled"
                elif cur_status == "running":
                    con.execute(
                        "UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=?",
                        (now, task_id),
                    )
                    ev = "task.updated"
                else:
                    return self._row_to_dict(row)
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        self._emit(ev, task)
        return task

    def is_cancel_requested(self, task_id: int) -> bool:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute("SELECT cancel_requested FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return bool(row and row["cancel_requested"])
            finally:
                con.close()

    def finish_task(
        self,
        task_id: int,
        status: str,
        *,
        summary: str = "",
        error_class: str = "",
        error_message: str = "",
        output_log: str = "",
    ) -> dict[str, Any] | None:
        if status not in ("done", "failed", "cancelled"):
            raise ValueError(f"Invalid terminal status: {status}")
        now = _utc_now_iso()
        trimmed_log = _truncate_log_tail(output_log)
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    UPDATE tasks
                    SET status=?, summary=?, error_class=?, error_message=?,
                        output_log=CASE WHEN ? != '' THEN ? ELSE output_log END,
                        pid=NULL, updated_at=?, finished_at=?
                    WHERE id=?
                    """,
                    (status, summary, error_class, error_message, trimmed_log, trimmed_log, now, now, task_id),
                )
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        self._emit(f"task.{status}", task)
        return task

    def consume_request_id(self, request_id: str, ttl_seconds: float = 300.0) -> bool:
        """Atomically record an Alexa requestId for intra-window replay protection."""
        state, _cached = self.claim_request_id(request_id, ttl_seconds=ttl_seconds)
        return state == "claimed"

    def claim_request_id(self, request_id: str, ttl_seconds: float = 300.0) -> tuple[str, str]:
        """Atomically claim a requestId for idempotent processing.

        Returns:
          ("claimed", "")       - first time seen; caller should process and call store_request_response()
          ("cached", resp_json) - already completed; caller can replay the cached JSON response
          ("in_flight", "")     - duplicate currently being processed
        """
        rid = (request_id or "").strip()
        if not rid:
            return "claimed", ""
        now_ts = time.time()
        expires = now_ts + max(1.0, float(ttl_seconds))
        with self._lock:
            con = self._connect()
            try:
                con.execute("DELETE FROM consumed_requests WHERE expires_at <= ?", (now_ts,))
                cur = con.execute(
                    "INSERT OR IGNORE INTO consumed_requests (request_id, status, response_json, expires_at) VALUES (?, 'processing', '', ?)",
                    (rid, expires),
                )
                if int(cur.rowcount or 0) == 1:
                    con.commit()
                    return "claimed", ""
                row = con.execute(
                    "SELECT status, response_json FROM consumed_requests WHERE request_id=?",
                    (rid,),
                ).fetchone()
                con.commit()
                if row and row["status"] == "done" and row["response_json"]:
                    return "cached", str(row["response_json"])
                return "in_flight", ""
            finally:
                con.close()

    def attach_request_task(self, request_id: str, task_id: int) -> None:
        """Link a claimed requestId to the created task_id for crash reconciliation."""
        rid = (request_id or "").strip()
        if not rid:
            return
        with self._lock:
            con = self._connect()
            try:
                con.execute("UPDATE consumed_requests SET task_id=? WHERE request_id=?", (int(task_id), rid))
                con.commit()
            finally:
                con.close()

    def get_request_record(self, request_id: str) -> dict[str, Any] | None:
        rid = (request_id or "").strip()
        if not rid:
            return None
        with self._lock:
            con = self._connect()
            try:
                row = con.execute(
                    "SELECT request_id, status, response_json, task_id FROM consumed_requests WHERE request_id=?",
                    (rid,),
                ).fetchone()
                if not row:
                    return None
                return {
                    "requestId": str(row["request_id"]),
                    "status": str(row["status"]),
                    "responseJson": str(row["response_json"] or ""),
                    "taskId": row["task_id"],
                }
            finally:
                con.close()

    def store_request_response(self, request_id: str, response_body: dict[str, Any], ttl_seconds: float = 300.0) -> None:
        rid = (request_id or "").strip()
        if not rid:
            return
        now_ts = time.time()
        expires = now_ts + max(1.0, float(ttl_seconds))
        raw = json.dumps(response_body, ensure_ascii=False)
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    "UPDATE consumed_requests SET status='done', response_json=?, expires_at=? WHERE request_id=?",
                    (raw, expires, rid),
                )
                con.commit()
            finally:
                con.close()

    @staticmethod
    def _terminate_orphan_pid(pid: int, task_id: int) -> None:
        """Best-effort termination of a surviving orphan OS process tree or Docker container."""
        import shutil
        import signal
        import subprocess

        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                # Only signal the process group if it is dedicated and not the bridge's own group.
                target_pgid = os.getpgid(pid)
                if target_pgid != os.getpgrp():
                    os.killpg(target_pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        docker_bin = shutil.which("docker")
        if docker_bin:
            try:
                subprocess.run(
                    [docker_bin, "rm", "-f", f"aab-task-{task_id}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass

    def reconcile_on_boot(self, *, terminate_orphans: bool = True) -> tuple[int, int]:
        """Reconcile leftover running tasks on boot using PID + creation timestamp.

        - Dead PID or mismatched creation timestamp (PID reuse) -> failed / 'interrupted'.
        - Same live process surviving a bridge crash -> optionally terminate orphan
          tree/container and mark failed / 'orphaned' so nothing keeps mutating disk.

        Returns (interrupted_count, orphaned_count). Queued tasks stay intact.
        """
        now = _utc_now_iso()
        interrupted = 0
        orphaned = 0
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute("SELECT id, pid, pid_started_at FROM tasks WHERE status='running'").fetchall()
                for row in rows:
                    tid = int(row["id"])
                    pid = row["pid"]
                    saved_start = row["pid_started_at"]
                    is_verified_alive = False
                    if pid and saved_start is not None and _is_pid_alive(int(pid)):
                        cur_start = _get_pid_start_time(int(pid))
                        is_verified_alive = cur_start is not None and abs(float(cur_start) - float(saved_start)) < 1.0
                    if is_verified_alive:
                        if terminate_orphans and pid and int(pid) != os.getpid():
                            self._terminate_orphan_pid(int(pid), tid)
                        msg = (
                            f"Bridge restarted while PID {pid} was still running; orphan terminated."
                            if terminate_orphans and pid and int(pid) != os.getpid()
                            else f"Bridge restarted while PID {pid} was still running (cannot reattach stdout/stderr)."
                        )
                        con.execute(
                            """
                            UPDATE tasks
                            SET status='failed', error_class='orphaned',
                                error_message=?, pid=NULL, pid_started_at=NULL, updated_at=?, finished_at=?
                            WHERE id=?
                            """,
                            (msg, now, now, tid),
                        )
                        orphaned += 1
                    else:
                        unverified_msg = (
                            f"Bridge restarted; legacy PID {pid} had no creation timestamp so it was not terminated."
                            if pid and saved_start is None
                            else "Bridge restarted while task was active."
                        )
                        con.execute(
                            """
                            UPDATE tasks
                            SET status='failed', error_class='interrupted',
                                error_message=?, pid=NULL, pid_started_at=NULL, updated_at=?, finished_at=?
                            WHERE id=?
                            """,
                            (unverified_msg, now, now, tid),
                        )
                        interrupted += 1
                con.commit()
            finally:
                con.close()
        return interrupted, orphaned

    def mark_interrupted_on_boot(self) -> int:
        """Mark leftover running tasks with dead/missing PIDs as interrupted on boot."""
        interrupted, _alive = self.reconcile_on_boot()
        return interrupted

    def approve_task_atomic(self, task_id: int) -> tuple[dict[str, Any] | None, bool]:
        """Atomically approve a task awaiting manual approval.

        Returns (task_dict_or_none, won_transition). Only the single caller with
        won_transition=True may submit the task to the scheduler.
        """
        now = _utc_now_iso()
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    """
                    UPDATE tasks
                    SET error_class='', error_message='', updated_at=?
                    WHERE id=? AND status='queued' AND error_class='awaiting_approval'
                    """,
                    (now, task_id),
                )
                won = int(cur.rowcount or 0) == 1
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        if won:
            self._emit("task.updated", task)
        return task, won

    def approve_task(self, task_id: int) -> dict[str, Any] | None:
        task, _won = self.approve_task_atomic(task_id)
        return task

    def get_queued_tasks(self) -> list[dict[str, Any]]:
        """Return approved queued tasks oldest-first so the scheduler can recover them after restart."""
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    "SELECT * FROM tasks WHERE status='queued' AND error_class != 'awaiting_approval' ORDER BY id ASC"
                ).fetchall()
                return [d for d in (self._row_to_dict(r) for r in rows) if d is not None]
            finally:
                con.close()

    def get_task(self, task_id: int, *, include_log: bool = False) -> dict[str, Any] | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return self._row_to_dict(row, include_log=include_log)
            finally:
                con.close()

    def get_latest_for_project(self, project: str, backend: str = "") -> dict[str, Any] | None:
        proj_norm = normalize_key(project)
        with self._lock:
            con = self._connect()
            try:
                if backend:
                    row = con.execute(
                        "SELECT * FROM tasks WHERE project_norm=? AND backend=? ORDER BY id DESC LIMIT 1",
                        (proj_norm, backend),
                    ).fetchone()
                else:
                    row = con.execute(
                        "SELECT * FROM tasks WHERE project_norm=? ORDER BY id DESC LIMIT 1",
                        (proj_norm,),
                    ).fetchone()
                return self._row_to_dict(row)
            finally:
                con.close()

    def get_latest_active_for_project(self, project: str, backend: str = "") -> dict[str, Any] | None:
        proj_norm = normalize_key(project)
        with self._lock:
            con = self._connect()
            try:
                if backend:
                    row = con.execute(
                        "SELECT * FROM tasks WHERE project_norm=? AND backend=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1",
                        (proj_norm, backend),
                    ).fetchone()
                else:
                    row = con.execute(
                        "SELECT * FROM tasks WHERE project_norm=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1",
                        (proj_norm,),
                    ).fetchone()
                return self._row_to_dict(row)
            finally:
                con.close()

    def list_tasks(
        self,
        *,
        status: str = "",
        project: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(500, int(limit or 100)))
        clauses: list[str] = []
        params: list[Any] = []
        if status and status in VALID_STATUSES:
            clauses.append("status = ?")
            params.append(status)
        if project:
            clauses.append("project_norm = ?")
            params.append(normalize_key(project))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute(
                    f"SELECT * FROM tasks {where} ORDER BY id DESC LIMIT ?",
                    params,
                ).fetchall()
                return [d for d in (self._row_to_dict(r) for r in rows) if d is not None]
            finally:
                con.close()

    def clear_finished_tasks(self) -> dict[str, Any]:
        """Delete done/failed/cancelled tasks and reset the ID sequence when safe.

        Active tasks (queued/running) are never touched. If no tasks remain, the
        next task ID resets to 1; otherwise the sequence is set to MAX(id).
        """
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute("DELETE FROM tasks WHERE status IN ('done', 'failed', 'cancelled')")
                deleted = int(cur.rowcount or 0)
                rem_row = con.execute("SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m FROM tasks").fetchone()
                remaining = int(rem_row["c"]) if rem_row else 0
                max_id = int(rem_row["m"]) if rem_row else 0
                reset_seq = False
                try:
                    if remaining == 0:
                        con.execute("DELETE FROM sqlite_sequence WHERE name='tasks'")
                        reset_seq = True
                    else:
                        con.execute("UPDATE sqlite_sequence SET seq=? WHERE name='tasks'", (max_id,))
                except sqlite3.OperationalError:
                    pass
                con.commit()
            finally:
                con.close()
        stats = self.stats()
        self.event_bus.publish(
            "tasks.cleared",
            {"deleted": deleted, "remaining": remaining, "resetSequence": reset_seq, "stats": stats},
        )
        return {"deleted": deleted, "remaining": remaining, "resetSequence": reset_seq, "stats": stats}

    def stats(self) -> dict[str, int]:
        counts = {s: 0 for s in VALID_STATUSES}
        counts["total"] = 0
        with self._lock:
            con = self._connect()
            try:
                rows = con.execute("SELECT status, COUNT(*) AS c FROM tasks GROUP BY status").fetchall()
                for r in rows:
                    st = str(r["status"])
                    c = int(r["c"])
                    if st in counts:
                        counts[st] = c
                    counts["total"] += c
            finally:
                con.close()
        return counts
