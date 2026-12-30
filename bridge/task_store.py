"""Persistent SQLite task store and real-time SSE event bus (zero external deps).

Gives Alexa Agent Bridge a true orchestration core decoupled from Alexa:
- Sequential numeric task IDs (#1, #2, ...)
- Durable statuses: queued | running | done | failed | cancelled
- Long-task heartbeat (updated_at) supporting 24h+ executions
- Structured error classification (auth, timeout, network, config, sandbox, cancelled, interrupted, agent_exit)
- Cooperative cancellation via cancel_requested flag + stored OS PID
- Restart recovery (leftover running/queued tasks marked interrupted on boot)
- Real-time pub/sub EventBus for Server-Sent Events (/events) and the monitoring UI (/ui)
"""

from __future__ import annotations

import datetime as dt
import json
import queue
import sqlite3
import threading
from pathlib import Path
from typing import Any

from i18n import normalize_key

VALID_STATUSES = ("queued", "running", "done", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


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
                    # Drop oldest event rather than blocking workers.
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


class TaskStore:
    """SQLite-backed task ledger with WAL mode and real-time EventBus notifications."""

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
                        pid INTEGER,
                        cancel_requested INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        updated_at TEXT NOT NULL,
                        finished_at TEXT
                    )
                    """
                )
                con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
                con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_norm, id DESC)")
                con.commit()
            finally:
                con.close()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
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
            "pid": row["pid"],
            "cancelRequested": bool(row["cancel_requested"]),
            "createdAt": row["created_at"],
            "startedAt": row["started_at"],
            "updatedAt": row["updated_at"],
            "finishedAt": row["finished_at"],
        }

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
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        proj_norm = normalize_key(project)
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    """
                    INSERT INTO tasks (tag_id, origin, backend, project, project_norm, task_text, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                    """,
                    (tag_id, origin, backend, project, proj_norm, task_text, now, now),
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
        with self._lock:
            con = self._connect()
            try:
                con.execute("UPDATE tasks SET pid=?, updated_at=? WHERE id=?", (pid, now, task_id))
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
    ) -> dict[str, Any] | None:
        if status not in ("done", "failed", "cancelled"):
            raise ValueError(f"Invalid terminal status: {status}")
        now = _utc_now_iso()
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    UPDATE tasks
                    SET status=?, summary=?, error_class=?, error_message=?, pid=NULL, updated_at=?, finished_at=?
                    WHERE id=?
                    """,
                    (status, summary, error_class, error_message, now, now, task_id),
                )
                con.commit()
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                task = self._row_to_dict(row)
            finally:
                con.close()
        self._emit(f"task.{status}", task)
        return task

    def mark_interrupted_on_boot(self) -> int:
        now = _utc_now_iso()
        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    """
                    UPDATE tasks
                    SET status='failed', error_class='interrupted',
                        error_message='Bridge restarted while task was active.',
                        pid=NULL, updated_at=?, finished_at=?
                    WHERE status IN ('queued', 'running')
                    """,
                    (now, now),
                )
                con.commit()
                return int(cur.rowcount or 0)
            finally:
                con.close()

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
                return self._row_to_dict(row)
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
