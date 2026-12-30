import logging
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Callable


FAIRNESS_INTERVAL = 5
JOB_PRIORITIES = {
    "recovery": ("recovery", "reconcile"),
    "transcription": ("message", "reprocess"),
    "new_message": ("new_message",),
    "resolve": ("resolve",),
    "history": ("history",),
}


class GmailJobQueue:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._changed = threading.Event()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, value TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, last_error TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                )"""
            )
            db.execute(
                "UPDATE jobs SET status = 'pending', retry_at = 0 "
                "WHERE status IN ('running', 'failed') "
                "OR (status = 'pending' AND retry_at > 0)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def enqueue(
        self, kind: str, value: str, job_id: str | None = None, *,
        retry_failed: bool = False,
    ) -> None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO jobs "
                "(id, kind, value, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?)",
                (job_id or uuid.uuid4().hex, kind, value, now, now),
            )
            if retry_failed:
                db.execute(
                    "UPDATE jobs SET status = 'pending', retry_at = 0, updated_at = ? "
                    "WHERE status = 'failed'",
                    (now,),
                )
        self.wake()

    def enqueue_messages(self, message_ids: set[str], urgent: bool = False) -> None:
        now = time.time()
        kind = "new_message" if urgent else "message"
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT INTO jobs "
                "(id, kind, value, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET kind = 'new_message' "
                "WHERE excluded.kind = 'new_message' AND jobs.kind = 'message' "
                "AND jobs.status = 'pending'",
                [(f"message:{message_id}", kind, message_id, now, now)
                 for message_id in sorted(message_ids)],
            )
        self.wake()

    def enqueue_resolutions(self, message_ids: set[str], recovery: bool = False) -> None:
        kind = "recovery" if recovery else "resolve"
        now = time.time()
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT INTO jobs "
                "(id, kind, value, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET status = 'pending', attempts = 0, "
                "retry_at = 0, last_error = NULL, created_at = excluded.created_at, "
                "updated_at = excluded.updated_at WHERE jobs.status = 'completed'",
                [(f"{kind}:{message_id}", kind, message_id, now, now)
                 for message_id in sorted(message_ids)],
            )
        self.wake()

    def enqueue_reconciliation(self) -> None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            outstanding = db.execute(
                "SELECT 1 FROM jobs WHERE kind = 'reconcile' "
                "AND status IN ('pending', 'running', 'failed') LIMIT 1"
            ).fetchone()
            if outstanding is None:
                db.execute(
                    "INSERT INTO jobs "
                    "(id, kind, value, status, created_at, updated_at) "
                    "VALUES (?, 'reconcile', '', 'pending', ?, ?)",
                    (uuid.uuid4().hex, now, now),
                )
        self.wake()

    def wake(self) -> None:
        self._changed.set()

    def claim(
        self, now: float, preferred: tuple[str, ...] = (),
    ) -> tuple[str, str, str, int] | None:
        priority_names = dict.fromkeys(
            (*preferred, "history", "resolve", "new_message", "transcription", "recovery")
        )
        order = " ".join(
            f"WHEN '{kind}' THEN {index}"
            for index, name in enumerate(priority_names) for kind in JOB_PRIORITIES[name]
        )
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id, kind, value, attempts FROM jobs "
                "WHERE status = 'pending' AND retry_at <= ? "
                f"ORDER BY CASE kind {order} ELSE {len(priority_names)} END, "
                "created_at, id LIMIT 1",
                (now,),
            ).fetchone()
            if row is not None:
                db.execute(
                    "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?",
                    (now, row[0]),
                )
            return row

    def complete(self, job_id: str, now: float) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE jobs SET status = 'completed', last_error = NULL, updated_at = ? "
                "WHERE id = ?",
                (now, job_id),
            )

    def fail(self, job_id: str, attempts: int, error: str, now: float) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE jobs SET status = 'failed', attempts = ?, retry_at = 0, "
                "last_error = ?, updated_at = ? WHERE id = ?",
                (attempts, error, now, job_id),
            )
        logging.error(
            "Gmail job %s failed; awaiting listener restart or Gmail notification: %s",
            job_id, error,
        )


def run_gmail_jobs(
    queue: GmailJobQueue,
    processor,
    stop_event: threading.Event,
    idle_callback: Callable[[], None] | None = None,
) -> None:
    skipped = {name: 0 for name in JOB_PRIORITIES if name != "history"}
    while not stop_event.is_set():
        queue._changed.clear()
        if idle_callback is not None:
            idle_callback()
        job = queue.claim(
            time.time(),
            preferred=tuple(
                name for name, count in skipped.items() if count >= FAIRNESS_INTERVAL
            ),
        )
        if job is None:
            while not stop_event.is_set():
                if queue._changed.wait(2 if idle_callback is not None else None):
                    break
                if idle_callback is not None and not stop_event.is_set():
                    idle_callback()
            continue
        job_id, kind, value, attempts = job
        for name, count in skipped.items():
            skipped[name] = (
                0 if kind in JOB_PRIORITIES[name] else min(count + 1, FAIRNESS_INTERVAL)
            )
        try:
            if kind == "history":
                processor.process_history_id(value, queue)
            elif kind in ("resolve", "recovery"):
                processor.process_queued_resolution(value, queue, recovery=kind == "recovery")
            elif kind in ("message", "new_message"):
                processor.process_queued_message(value)
            elif kind == "reprocess":
                processor.reprocess_message_id(value)
            elif kind == "reconcile":
                processor.reconcile_recent_voicemails(queue=queue)
            else:
                raise ValueError(f"Unknown Gmail job type: {kind}")
        except Exception as exc:
            logging.exception("Gmail job %s failed", job_id)
            queue.fail(job_id, attempts + 1, str(exc), time.time())
        else:
            queue.complete(job_id, time.time())
