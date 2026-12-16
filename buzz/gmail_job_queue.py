import logging
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Callable


class GmailJobQueue:
    def __init__(self, path: Path) -> None:
        self.path = path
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
                "WHERE status = 'running'"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def enqueue(self, kind: str, value: str, job_id: str | None = None) -> None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO jobs "
                "(id, kind, value, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?)",
                (job_id or uuid.uuid4().hex, kind, value, now, now),
            )

    def enqueue_messages(self, message_ids: set[str]) -> None:
        now = time.time()
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT OR IGNORE INTO jobs "
                "(id, kind, value, status, created_at, updated_at) "
                "VALUES (?, 'message', ?, 'pending', ?, ?)",
                [(f"message:{message_id}", message_id, now, now)
                 for message_id in sorted(message_ids)],
            )

    def claim(self, now: float) -> tuple[str, str, str, int] | None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT id, kind, value, attempts FROM jobs "
                "WHERE status = 'pending' AND retry_at <= ? "
                "ORDER BY CASE WHEN kind = 'history' THEN 0 "
                "WHEN kind = 'reconcile' THEN 1 ELSE 2 END, created_at, id LIMIT 1",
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
        delay = min(300, 5 * (2 ** min(attempts - 1, 6)))
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE jobs SET status = 'pending', attempts = ?, retry_at = ?, "
                "last_error = ?, updated_at = ? WHERE id = ?",
                (attempts, now + delay, error, now, job_id),
            )
        logging.error("Gmail job %s failed; retrying in %s seconds: %s", job_id, delay, error)


def run_gmail_jobs(
    queue: GmailJobQueue,
    processor,
    stop_event: threading.Event,
    idle_callback: Callable[[], None] | None = None,
) -> None:
    while not stop_event.is_set():
        if idle_callback is not None:
            idle_callback()
        job = queue.claim(time.time())
        if job is None:
            stop_event.wait(2)
            continue
        job_id, kind, value, attempts = job
        try:
            if kind == "history":
                processor.process_history_id(value, queue)
            elif kind == "message":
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
