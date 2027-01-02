import argparse
import calendar
import datetime
import hashlib
import hmac
import io
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from collections import Counter, deque
from collections.abc import Generator, Iterable, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from flask import (
    Flask, Response, abort, flash, has_request_context, jsonify, redirect, render_template,
    request, send_file, session, url_for,
)
from platformdirs import user_cache_dir
from waitress import serve
from werkzeug.datastructures import MultiDict

from buzz.__version__ import VERSION
from buzz.backup import BackupLocations
from buzz.build_info import get_build_version
from buzz.call_history import (
    BUSINESS_LINE_LABELS, CallHistory, DailyCallMetrics, call_timestamp, phone_number,
)
from buzz.ffmpeg_utils import audio_stream_duration, find_ffprobe
from buzz.gmail import GmailError, create_gmail_service, get_message_attachment
from buzz.headless import current_memory_usage
from buzz.pip_utils import subprocess_hide_window_kwargs
from buzz.store.keyring_store import get_secret
from buzz.transcript_text import (
    extract_voicemail_names, parse_transcript_text, transcript_paths,
)
from buzz.transcript_events import TranscriptEvents
from buzz.transcriber.transcriber import SUPPORTED_EXTENSIONS


class WebAppError(RuntimeError):
    pass


class _VoicemailAttachmentNotFound(Exception):
    pass


@dataclass(frozen=True)
class _CallTrendRow:
    period: str
    incoming: int | None
    voicemail: int
    autoattendant: int | None
    missed: int | None


@dataclass(frozen=True)
class _CallTrend:
    rows: list[_CallTrendRow]
    series: list[tuple[str, str, str, list[tuple[str, str, str, int]]]]
    maximum: int
    labels: list[tuple[float, str]]
    partial: bool


def _call_activity_trend(
    daily: DailyCallMetrics, missed: dict[str, int] | None,
    start: datetime.date, end: datetime.date, grouping: str,
) -> _CallTrend:
    if grouping == "daily":
        periods = [(start + datetime.timedelta(days=i)).isoformat()
                   for i in range((end - start).days + 1)]
    else:
        first = start.year * 12 + start.month - 1
        last = end.year * 12 + end.month - 1
        periods = [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(first, last + 1)]

    def grouped(counts: dict[str, int] | None) -> Counter[str] | None:
        if counts is None:
            return None
        result: Counter[str] = Counter()
        for day, count in counts.items():
            result[day if grouping == "daily" else day[:7]] += count
        return result

    auto = grouped(daily.autoattendant)
    historical = grouped(daily.historical)
    voicemail = grouped(daily.voicemail)
    missed_counts = grouped(missed)
    assert voicemail is not None
    rows = [
        _CallTrendRow(
            period,
            ((auto[period] if auto is not None else 0)
             + (historical[period] if historical is not None else 0))
            if auto is not None or historical is not None else None,
            voicemail[period],
            auto[period] if auto is not None else None,
            missed_counts[period] if missed_counts is not None else None,
        )
        for period in periods
    ]
    definitions = (
        ("Known incoming", "#8fb7ff", "", [row.incoming for row in rows]),
        ("Voicemail", "#f7c77f", "8 4", [row.voicemail for row in rows]),
        ("Autoattendant", "#62dbc0", "3 4", [row.autoattendant for row in rows]),
        ("Missed calls", "#f18f9b", "10 4 2 4", [row.missed for row in rows]),
    )
    maximum = max(
        1, *(value for row in rows for value in
             (row.incoming, row.voicemail, row.autoattendant, row.missed) if value is not None)
    )
    series = []
    for label, color, dash, values in definitions:
        points = []
        if values[0] is not None:
            for index, value in enumerate(values):
                assert value is not None
                x = 55 + (900 * index / (len(rows) - 1) if len(rows) > 1 else 450)
                y = 220 - value * 200 / maximum
                points.append((f"{x:.2f}", f"{y:.2f}", rows[index].period, value))
        series.append((label, color, dash, points))
    labels = sorted({round(i * (len(rows) - 1) / 4) for i in range(5)})
    return _CallTrend(
        rows, series, maximum,
        [(55 + (900 * i / (len(rows) - 1) if len(rows) > 1 else 450), rows[i].period)
         for i in labels],
        auto is None or historical is None,
    )


FOLLOWUP_STATUSES = (
    "new", "in_progress", "called_patient", "patient_called_reception",
    "technician_required", "completed",
)
FOLLOWUP_LABELS = {
    "new": "New", "in_progress": "In progress", "called_patient": "Called Patient",
    "patient_called_reception": "Patient Called Reception",
    "technician_required": "Technician Required", "completed": "Completed",
}
DEFAULT_PRIORITIES = ("Low", "Normal", "Medium", "High", "Urgent")
PRIORITY_FILTER_RANK = {
    value: rank for rank, value in enumerate(("urgent", "high", "medium", "low", "normal"))
}
PRIORITY_MANAGEMENT_ENABLED = False
SOURCE_PRIORITY = (
    "coalesce((SELECT priority FROM followup.priorities "
    "WHERE key = followup_key(path, data)), json_extract(data, '$.voicemail_priority'), '')"
)
EFFECTIVE_PRIORITY = f"effective_priority({SOURCE_PRIORITY})"


def _normalize_priority(value: str | None) -> str:
    return (value or "").strip().casefold()


def _priority_filter_sort_key(choice: tuple[str, str]) -> tuple[int, str]:
    value, _ = choice
    return PRIORITY_FILTER_RANK.get(value, len(PRIORITY_FILTER_RANK)), value


def _is_high_priority(value: str | None) -> bool:
    priority = _normalize_priority(value)
    return bool(priority) and priority not in {
        "normal", "medium", "low", "none", "standard", "routine", "ordinary",
    }


@dataclass
class TranscriptRecord:
    record_id: str
    path: str
    filename: str
    source_file: str
    source_created: str
    source_modified: str
    email_date: str
    gmail_message_id: str
    extracted_date: str
    extracted_time: str
    extracted_phone: str
    transcript: str
    received_date: str = ""
    transcribed_date: str = ""
    voicemail_date: str = ""
    voicemail_time: str = ""
    voicemail_priority: str = ""
    caller_id: str = ""
    caller_name: str = ""
    patient_name: str = ""
    related_name: str = ""
    followup_status: str = "new"
    followup_note: str = ""

    @property
    def high_priority(self) -> bool:
        return _is_high_priority(self.voicemail_priority)

    @property
    def caller_number(self) -> str:
        return _caller_number(self.caller_id)

    @property
    def matching_numbers(self) -> frozenset[str]:
        return _matching_numbers(self.caller_id, self.extracted_phone)

    @property
    def matching_number(self) -> str:
        return self.caller_number or _caller_number(self.extracted_phone)

    @property
    def gmail_attachment_filename(self) -> str | None:
        if (
            not self.source_file
            or not re.fullmatch(r"[A-Za-z0-9_-]+", self.gmail_message_id)
        ):
            return None
        prefix = f"{self.gmail_message_id[:12]}-"
        source_name = Path(self.source_file).name
        if not source_name.startswith(prefix):
            return None
        filename = source_name[len(prefix):]
        if Path(filename).suffix.lower() not in SUPPORTED_EXTENSIONS:
            return None
        return filename

    def searchable_text(self) -> str:
        return " ".join(
            (
                self.filename,
                self.source_file,
                self.source_created,
                self.source_modified,
                self.email_date,
                self.received_date,
                self.voicemail_date,
                self.voicemail_time,
                self.voicemail_priority,
                self.caller_id,
                self.extracted_date,
                self.extracted_time,
                self.extracted_phone,
                self.transcript,
            )
        ).lower()


def load_transcripts(directory: str) -> list[TranscriptRecord]:
    root = Path(directory)
    if not root.is_dir():
        raise WebAppError(f"Transcript directory does not exist: {directory}")

    records = []
    for path in sorted(transcript_paths(root)):
        try:
            records.append(parse_transcript(path))
        except OSError as exc:
            raise WebAppError(f"Could not read transcript '{path}': {exc}") from exc
    return records


def parse_transcript(path: Path) -> TranscriptRecord:
    content = path.read_text(encoding="utf-8")
    metadata, transcript = parse_transcript_text(content)
    caller_name, patient_name, related_name = extract_voicemail_names(transcript)

    record_id = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return TranscriptRecord(
        record_id=record_id,
        path=str(path),
        filename=path.name,
        source_file=metadata.get("Source file", ""),
        source_created=metadata.get("Source created", ""),
        source_modified=metadata.get("Source modified", ""),
        email_date=metadata.get("Email date", ""),
        received_date=metadata.get("Received date", ""),
        transcribed_date=metadata.get("Transcribed date") or _transcribed_date_fallback(path),
        voicemail_date=metadata.get("Voicemail date", ""),
        voicemail_time=metadata.get("Voicemail time", ""),
        voicemail_priority=metadata.get("Priority", ""),
        caller_id=metadata.get("Caller ID", ""),
        gmail_message_id=metadata.get("Gmail message ID", ""),
        extracted_date=metadata.get("Extracted date", ""),
        extracted_time=metadata.get("Extracted time", ""),
        extracted_phone=metadata.get("Extracted phone", ""),
        transcript=transcript.strip(),
        caller_name=caller_name,
        patient_name=patient_name,
        related_name=related_name,
    )


def _transcribed_date_fallback(path: Path) -> str:
    match = re.search(
        r"\(transcribed on (\d{2}-[^-()]+-\d{4} \d{2}-\d{2}-\d{2})\)",
        path.name, re.IGNORECASE,
    )
    if match:
        try:
            return datetime.datetime.strptime(
                match.group(1), "%d-%b-%Y %H-%M-%S"
            ).isoformat(" ", timespec="seconds")
        except ValueError:
            logging.warning("Invalid transcription date in filename %s", path.name)
    return datetime.datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(
        " ", timespec="seconds"
    )


class TranscriptIndex:
    FULL_RESCAN_SECONDS = 300

    def __init__(self, directory: str, events: TranscriptEvents | None = None) -> None:
        self.root = Path(directory)
        self.events = events
        self._watcher_failed = False
        self.followup_path = self.root / ".buzz-followup.sqlite3"
        root_id = hashlib.sha256(
            os.path.normcase(str(self.root.absolute())).encode("utf-8")
        ).hexdigest()
        self.path = Path(user_cache_dir("Buzz")) / "transcript-indexes" / f"{root_id}.sqlite3"
        self.lock = threading.Lock()
        self.last_full_scan = 0.0
        self._call_history_monitor: sqlite3.Connection | None = None
        self._call_history_identity: tuple[int, int] | None = None
        self._snapshot_call_version: tuple[tuple[int, int], int] | None = None
        self._contact_cache_version: tuple[tuple[int, int], int] | None = None
        self._contact_cache: tuple[dict[str, str], dict[str, str]] = ({}, {})
        self._data_monitors: dict[Path, tuple[tuple[int, int], sqlite3.Connection]] = {}
        self._matched_versions: tuple[
            tuple[tuple[int, int], int], tuple[tuple[int, int], int],
            tuple[tuple[int, int], int],
        ] | None = None

    def close(self) -> None:
        with self.lock:
            if self._call_history_monitor is not None:
                self._call_history_monitor.close()
                self._call_history_monitor = None
            for _, connection in self._data_monitors.values():
                connection.close()
            self._data_monitors.clear()
            self._matched_versions = None

    def _data_version(self, path: Path) -> tuple[tuple[int, int], int]:
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        monitor = self._data_monitors.get(path)
        if monitor is None or monitor[0] != identity:
            if monitor is not None:
                monitor[1].close()
            connection = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False,
            )
            monitor = (identity, connection)
            self._data_monitors[path] = monitor
        return identity, monitor[1].execute("PRAGMA data_version").fetchone()[0]

    def _call_history_version(self, path: Path) -> tuple[tuple[int, int], int]:
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if self._call_history_monitor is None or identity != self._call_history_identity:
            if self._call_history_monitor is not None:
                self._call_history_monitor.close()
            # SQLite data_version is meaningful only across reads on one connection.
            self._call_history_monitor = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False,
            )
            self._call_history_identity = identity
            self._contact_cache_version = None
        version = self._call_history_monitor.execute("PRAGMA data_version").fetchone()[0]
        return identity, version

    def _reception_contact_maps(
        self, db: sqlite3.Connection,
    ) -> tuple[dict[str, str], dict[str, str]]:
        path = self.root / ".buzz-call-history.sqlite3"
        version = self._call_history_version(path)
        if version == self._snapshot_call_version == self._contact_cache_version:
            return self._contact_cache
        contacts = CallHistory.reception_contact_maps(db)
        if version == self._snapshot_call_version == self._call_history_version(path):
            self._contact_cache_version = version
            self._contact_cache = contacts
        return contacts

    @contextmanager
    def _snapshot(self) -> Generator[sqlite3.Connection, None, None]:
        with self.lock:
            if not self.root.is_dir():
                raise WebAppError(f"Transcript directory does not exist: {self.root}")
            refreshed_indexes = (
                request.environ.setdefault("buzz.refreshed_transcript_indexes", set())
                if has_request_context() else None
            )
            refresh_needed = refreshed_indexes is None or self not in refreshed_indexes
            full_scan = refresh_needed and (
                not self.last_full_scan
                or time.monotonic() - self.last_full_scan >= self.FULL_RESCAN_SECONDS
            )
            changes: tuple[set[Path], bool] | None = None
            scan_folder = refresh_needed
            if refresh_needed and self.events is not None:
                if self.events.is_running():
                    self._watcher_failed = False
                    changes = self.events.take_changes()
                    full_scan = full_scan or changes[1]
                    scan_folder = full_scan
                elif not self._watcher_failed:
                    logging.error("Transcript filesystem watcher stopped; scanning on requests")
                    self._watcher_failed = True
            succeeded = False
            matched_versions = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    descriptor = os.open(
                        self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                    )
                except FileExistsError:
                    pass
                else:
                    os.close(descriptor)
                try:
                    descriptor = os.open(
                        self.followup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                    )
                except FileExistsError:
                    pass
                else:
                    os.close(descriptor)
                with closing(sqlite3.connect(self.path, timeout=30, uri=True)) as db:
                    db.execute("PRAGMA secure_delete = ON")
                    db.execute("ATTACH DATABASE ? AS followup", (str(self.followup_path),))
                    db.execute("PRAGMA followup.secure_delete = ON")
                    call_history_path = self.root / ".buzz-call-history.sqlite3"
                    has_call_history = call_history_path.exists()
                    before_call_version = None
                    if has_call_history:
                        before_call_version = self._call_history_version(call_history_path)
                        db.execute(
                            "ATTACH DATABASE ? AS call_history",
                            (call_history_path.resolve().as_uri() + "?mode=ro",),
                        )
                    else:
                        if self._call_history_monitor is not None:
                            self._call_history_monitor.close()
                            self._call_history_monitor = None
                        self._call_history_identity = None
                        self._contact_cache_version = None
                        self._snapshot_call_version = None
                    db.create_function("high_priority", 1, _is_high_priority)
                    db.create_function("normalize_priority", 1, _normalize_priority)
                    db.create_function("normalize_phone", 1, _normalized_phone_text)
                    db.create_function("followup_key", 2, self._followup_key)
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        versions = None
                        if has_call_history:
                            current_call_version = self._call_history_version(call_history_path)
                            snapshot_call_version = (
                                current_call_version if current_call_version == before_call_version
                                else None
                            )
                            self._snapshot_call_version = snapshot_call_version
                            if snapshot_call_version is not None:
                                versions = (
                                    self._data_version(self.path),
                                    self._data_version(self.followup_path),
                                    snapshot_call_version,
                                )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS transcripts (
                                path TEXT PRIMARY KEY, record_id TEXT NOT NULL,
                                mtime INTEGER NOT NULL, ctime INTEGER NOT NULL,
                                size INTEGER NOT NULL, inode TEXT NOT NULL, device TEXT NOT NULL,
                                calendar_date TEXT, email_date TEXT NOT NULL,
                                source_created TEXT NOT NULL, searchable TEXT NOT NULL,
                                filename_phone TEXT NOT NULL, source_phone TEXT NOT NULL,
                                extracted_phone TEXT NOT NULL, transcript_phone TEXT NOT NULL,
                                data TEXT NOT NULL
                            )"""
                        )
                        db.execute(
                            "CREATE INDEX IF NOT EXISTS transcript_id ON transcripts(record_id)"
                        )
                        db.execute(
                            "CREATE INDEX IF NOT EXISTS transcript_date ON transcripts(calendar_date)"
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.states (
                                key TEXT PRIMARY KEY, status TEXT NOT NULL,
                                note TEXT NOT NULL DEFAULT ''
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.called_patient_calls (
                                key TEXT PRIMARY KEY, last_start TEXT NOT NULL
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.priorities (
                                key TEXT PRIMARY KEY, priority TEXT NOT NULL
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.priority_choices (
                                normalized TEXT PRIMARY KEY, label TEXT NOT NULL
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.retired_priorities (
                                normalized TEXT PRIMARY KEY
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.followup_choices (
                                status TEXT PRIMARY KEY, label TEXT NOT NULL,
                                normalized TEXT NOT NULL UNIQUE
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.saved_reports (
                                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                                report TEXT NOT NULL, filters TEXT NOT NULL
                            )"""
                        )
                        db.execute(
                            """CREATE TABLE IF NOT EXISTS followup.report_results (
                                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                                report TEXT NOT NULL, saved_at TEXT NOT NULL, records TEXT NOT NULL
                            )"""
                        )
                        retired = {
                            row[0] for row in db.execute(
                                "SELECT normalized FROM followup.retired_priorities"
                            )
                        }
                        retired.add("")
                        db.create_function(
                            "effective_priority", 1,
                            lambda value: "Normal" if _normalize_priority(value) in retired
                            else value,
                        )
                        db.execute(
                            "CREATE TABLE IF NOT EXISTS followup.settings (key TEXT PRIMARY KEY)"
                        )
                        changes_before_refresh = db.total_changes
                        if scan_folder:
                            self._refresh(db, full_scan)
                        elif changes and changes[0]:
                            self._refresh_paths(db, changes[0])
                        if not db.execute(
                            "SELECT 1 FROM followup.settings WHERE key = 'initialized'"
                        ).fetchone():
                            db.execute(
                                "INSERT OR IGNORE INTO followup.states (key, status) "
                                "SELECT followup_key(path, data), 'completed' FROM transcripts"
                            )
                            db.execute("INSERT INTO followup.settings VALUES ('initialized')")
                        if has_call_history:
                            if (
                                versions is None
                                or versions != self._matched_versions
                                or db.total_changes != changes_before_refresh
                            ):
                                self._mark_called_patients(db)
                                matched_versions = versions
                        else:
                            self._matched_versions = None
                        yield db
                if matched_versions is not None:
                    self._matched_versions = matched_versions
                if full_scan:
                    self.last_full_scan = time.monotonic()
                if refreshed_indexes is not None:
                    refreshed_indexes.add(self)
                succeeded = True
            except (OSError, sqlite3.Error) as exc:
                raise WebAppError(f"Could not update transcript index: {exc}") from exc
            finally:
                if not succeeded and changes is not None and self.events is not None:
                    self.events.restore_changes(*changes)

    @staticmethod
    def _signature(path: Path) -> tuple[int, int, int, str, str]:
        stat = path.stat()
        return (
            stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size,
            str(stat.st_ino), str(stat.st_dev),
        )

    def _followup_key(self, path: str, data: str) -> str:
        record = json.loads(data)
        message_id = record.get("gmail_message_id", "")
        if message_id:
            source_name = record.get("source_file", "").replace("\\", "/").rsplit("/", 1)[-1]
            return json.dumps(
                ["gmail", message_id, source_name],
                ensure_ascii=False,
            )
        return json.dumps(
            ["path", Path(path).relative_to(self.root).as_posix()], ensure_ascii=False
        )

    def _refresh(self, db: sqlite3.Connection, full_scan: bool) -> None:
        existing = {
            row[0]: tuple(row[1:]) for row in db.execute(
                "SELECT path, mtime, ctime, size, inode, device FROM transcripts"
            )
        }
        found = set()
        for path in sorted(transcript_paths(self.root)):
            path_string = str(path)
            found.add(path_string)
            signature = self._signature(path)
            if not full_scan and existing.get(path_string) == signature:
                continue
            self._refresh_path(db, path, signature, existing.get(path_string) == signature)
        db.executemany(
            "DELETE FROM transcripts WHERE path = ?",
            ((path,) for path in existing.keys() - found),
        )

    def _refresh_paths(self, db: sqlite3.Connection, paths: set[Path]) -> None:
        for relative in sorted(paths):
            path = self.root / relative
            try:
                signature = self._signature(path)
            except FileNotFoundError:
                db.execute("DELETE FROM transcripts WHERE path = ?", (str(path),))
                continue
            existing = db.execute(
                "SELECT mtime, ctime, size, inode, device FROM transcripts WHERE path = ?",
                (str(path),),
            ).fetchone()
            if existing != signature:
                self._refresh_path(db, path, signature, False)

    def _refresh_path(
        self, db: sqlite3.Connection, path: Path,
        signature: tuple[int, int, int, str, str], unchanged: bool,
    ) -> None:
        path_string = str(path)
        record = parse_transcript(path)
        if self._signature(path) != signature:
            raise WebAppError(f"Transcript changed while being indexed: {path}")
        data = json.dumps(asdict(record), ensure_ascii=False)
        record_date = _record_date(record)
        calendar_date = record_date.isoformat() if record_date else None
        filename_phone = _filename_phone(record.filename, record.gmail_message_id)
        source_phone = _filename_phone(record.source_file, record.gmail_message_id)
        if unchanged:
            cached = db.execute(
                "SELECT data, calendar_date, filename_phone, source_phone "
                "FROM transcripts WHERE path = ?",
                (path_string,),
            ).fetchone()
            if cached == (data, calendar_date, filename_phone, source_phone):
                return
        db.execute(
            """INSERT OR REPLACE INTO transcripts
                (path, record_id, mtime, ctime, size, inode, device,
                 calendar_date, email_date, source_created, searchable, filename_phone, source_phone,
                 extracted_phone, transcript_phone, data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                path_string, record.record_id, *signature,
                calendar_date,
                record.received_date or record.email_date, record.source_created,
                record.searchable_text(),
                filename_phone, source_phone,
                _normalized_phone_text(record.extracted_phone),
                _normalized_phone_text(record.transcript),
                data,
            ),
        )

    def _followup_call_context(self, db: sqlite3.Connection) -> tuple[set[str], dict[str, str]]:
        row = db.execute(
            "SELECT value FROM call_history.settings WHERE key = 'business_lines'"
        ).fetchone()
        business_numbers = (
            {phone_number(value) for value in json.loads(row[0]).values()} if row else set()
        )
        return business_numbers, self._reception_contact_maps(db)[1]

    @staticmethod
    def _latest_followup_calls(
        db: sqlite3.Connection, record: TranscriptRecord,
        business_numbers: set[str], incoming: dict[str, str],
    ) -> tuple[str, str]:
        number = phone_number(record.caller_id)
        after = _called_patient_after(record)
        if not number or number in business_numbers or after is None:
            return "", ""
        cutoff = after.isoformat(sep=" ")
        row = db.execute(
            """SELECT start_time FROM call_history.calls
               WHERE receiving_number = ? AND caller_number != receiving_number
                   AND json_extract(data, '$."Calling/Receiving"') = 'Calling'
                   AND start_time > ?
               ORDER BY start_time DESC LIMIT 1""",
            (number, cutoff),
        ).fetchone()
        incoming_start = incoming.get(number, "")
        return row[0] if row else "", incoming_start if incoming_start > cutoff else ""

    def _mark_called_patients(self, db: sqlite3.Connection) -> None:
        candidates = db.execute(
            """SELECT data, followup_key(path, data),
                      coalesce((SELECT status FROM followup.states
                          WHERE key = followup_key(path, data)), 'new')
               FROM transcripts
               WHERE coalesce((SELECT status FROM followup.states
                   WHERE key = followup_key(path, data)), 'new')
                   IN ('new', 'in_progress', 'called_patient')"""
        ).fetchall()
        if not candidates:
            return
        business_numbers, incoming = self._followup_call_context(db)
        for data, key, status in candidates:
            record = TranscriptRecord(**json.loads(data))
            outgoing_start, incoming_start = self._latest_followup_calls(
                db, record, business_numbers, incoming
            )
            if incoming_start > outgoing_start:
                latest, new_status = incoming_start, "patient_called_reception"
            elif status != "called_patient":
                latest, new_status = outgoing_start, "called_patient"
            else:
                continue
            if not latest:
                continue
            previous = db.execute(
                "SELECT last_start FROM followup.called_patient_calls WHERE key = ?", (key,)
            ).fetchone()
            if previous is not None and latest <= previous[0]:
                continue
            updated = db.execute(
                "INSERT INTO followup.states (key, status) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET status = excluded.status "
                "WHERE status IN ('new', 'in_progress', 'called_patient')",
                (key, new_status),
            )
            if not updated.rowcount:
                continue
            db.execute(
                "INSERT INTO followup.called_patient_calls (key, last_start) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET last_start = excluded.last_start",
                (key, latest),
            )

    def bulk_update_followups(
        self, source: str, target: str, calls: str, date_from: str, date_to: str,
        expected_preview: str | None = None,
    ) -> tuple[int, int, int, str]:
        if calls not in ("without", "with", "all"):
            raise ValueError("Invalid call filter.")
        if date_from:
            _parse_calendar_date(date_from)
        if date_to:
            _parse_calendar_date(date_to)
        if date_from and date_to and date_from > date_to:
            raise ValueError("Start date must not be after end date.")
        with self._snapshot() as db:
            statuses = set(FOLLOWUP_LABELS) | {
                row[0] for row in db.execute("SELECT status FROM followup.followup_choices")
            }
            if source not in statuses or target not in statuses:
                raise ValueError("Invalid follow-up status.")
            if source == target:
                raise ValueError("Choose different source and destination statuses.")
            databases = {row[1] for row in db.execute("PRAGMA database_list")}
            has_calls = "call_history" in databases and bool(db.execute(
                "SELECT 1 FROM call_history.calls LIMIT 1"
            ).fetchone())
            if calls != "all" and not has_calls:
                raise ValueError("Import call records before reviewing follow-ups.")
            row = (
                db.execute(
                    "SELECT value FROM call_history.settings WHERE key = 'business_lines'"
                ).fetchone() if has_calls else None
            )
            lines = json.loads(row[0]) if row else {}
            business_numbers = {phone_number(value) for value in lines.values()}
            fax = phone_number(lines.get("Fax", ""))
            incoming = self._reception_contact_maps(db)[1] if has_calls else {}
            groups: dict[str, list[tuple[TranscriptRecord, str | None]]] = {}
            for key, data, calendar_date in db.execute(
                """SELECT followup_key(t.path, t.data), t.data, t.calendar_date FROM transcripts t
                   LEFT JOIN followup.states s ON s.key = followup_key(t.path, t.data)
                   WHERE coalesce(s.status, 'new') = ?""",
                (source,),
            ):
                groups.setdefault(key, []).append(
                    (TranscriptRecord(**json.loads(data)), calendar_date)
                )

            eligible: dict[str, str] = {}
            kept_call = uncertain = 0
            for key, records in groups.items():
                if (date_from or date_to) and not any(
                    day and (not date_from or day >= date_from) and (not date_to or day <= date_to)
                    for _, day in records
                ):
                    continue
                has_call = unknown = False
                latest = ""
                for record, _ in records:
                    if not has_calls:
                        continue
                    number = phone_number(record.caller_id)
                    window = _voicemail_received_window(record)
                    if not number or number in business_numbers or window is None:
                        unknown = True
                        continue
                    earliest, latest_time = window
                    incoming_start = incoming.get(number, "")
                    if incoming_start > latest_time.isoformat(sep=" "):
                        latest = max(latest, incoming_start)
                    for start, caller, duration in db.execute(
                        """SELECT start_time, caller_number,
                                  json_extract(data, '$."Call duration"')
                           FROM call_history.calls
                           WHERE receiving_number = ? AND caller_number != receiving_number
                               AND json_extract(data, '$."Calling/Receiving"') = 'Calling'
                               AND start_time >= ?""",
                        (number, earliest.isoformat(sep=" ")),
                    ):
                        latest = max(latest, start)
                        if fax and caller == fax:
                            continue
                        if not isinstance(duration, str) or not re.fullmatch(
                            r"\d+:[0-5]\d:[0-5]\d", duration
                        ):
                            unknown = True
                        elif any(char in "123456789" for char in duration):
                            if start > latest_time.isoformat(sep=" "):
                                has_call = True
                            else:
                                unknown = True
                if has_call:
                    kept_call += 1
                elif unknown:
                    uncertain += 1
                if (
                    calls == "all" or (calls == "with" and has_call)
                    or (calls == "without" and not has_call and not unknown)
                ):
                    eligible[key] = latest
            preview = hashlib.sha256(
                json.dumps(
                    [source, target, calls, date_from, date_to, sorted(eligible.items())],
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            if expected_preview is not None:
                if not hmac.compare_digest(preview.encode(), expected_preview.encode()):
                    raise ValueError("Follow-ups changed. Preview the update again.")
                for key, latest in eligible.items():
                    db.execute(
                        "INSERT INTO followup.states (key, status) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET status = excluded.status",
                        (key, target),
                    )
                    if latest:
                        db.execute(
                            """INSERT INTO followup.called_patient_calls (key, last_start)
                               VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET
                                   last_start = max(last_start, excluded.last_start)""",
                            (key, latest),
                        )
            return len(eligible), kept_call, uncertain, preview

    @staticmethod
    def _filters(
        query: str, date: str, phone: str, gmail_id: str = "",
        priority_only: bool = False, date_from: str = "", date_to: str = "",
        followup_status: Sequence[str] = (),
        priority_value: Sequence[str] = (),
        caller: str = "",
        expand_phone: bool = False,
    ) -> tuple[str, list[str]]:
        clauses = []
        parameters = []
        if query:
            clauses.append(
                f"(instr(searchable, ?) > 0 OR instr(normalize_priority({EFFECTIVE_PRIORITY}), ?) > 0)"
            )
            parameters.extend((query, query.casefold()))
        if date:
            clauses.append(
                "(instr(email_date, ?) > 0 OR instr(source_created, ?) > 0)"
            )
            parameters.extend((date, date))
        if phone:
            normalized = _normalized_phone_text(phone)
            if not normalized:
                clauses.append("0")
            else:
                phone_clause = (
                    "(instr(filename_phone, ?) > 0 OR instr(source_phone, ?) > 0 "
                    "OR instr(extracted_phone, ?) > 0 OR instr(transcript_phone, ?) > 0 "
                    "OR instr(normalize_phone(coalesce(json_extract(data, '$.caller_id'), '')), ?) > 0"
                )
                if expand_phone:
                    phone_clause += (
                        " OR match_phone(coalesce(json_extract(data, '$.caller_id'), ''), "
                        "coalesce(json_extract(data, '$.extracted_phone'), '')) = 1"
                    )
                clauses.append(phone_clause + ")")
                parameters.extend((normalized,) * 5)
        if caller:
            clauses.append(
                "match_caller(coalesce(json_extract(data, '$.caller_id'), ''), "
                "coalesce(json_extract(data, '$.extracted_phone'), '')) = 1"
            )
        if gmail_id:
            clauses.append(
                "instr(lower(json_extract(data, '$.gmail_message_id')), ?) = 1"
            )
            parameters.append(gmail_id)
        priority_clauses = []
        if priority_only or "high" in priority_value:
            priority_clauses.append(f"high_priority({EFFECTIVE_PRIORITY}) = 1")
        if priority_value:
            values = [
                "" if value == "missing" else value.removeprefix("value:")
                for value in priority_value if value != "high"
            ]
            if values:
                placeholders = ", ".join("?" for _ in values)
                priority_clauses.append(
                    f"normalize_priority({EFFECTIVE_PRIORITY}) IN ({placeholders})"
                )
                parameters.extend(values)
        if priority_clauses:
            clauses.append(f"({' OR '.join(priority_clauses)})")
        if date_from:
            clauses.append("calendar_date >= ?")
            parameters.append(date_from)
        if date_to:
            clauses.append("calendar_date <= ?")
            parameters.append(date_to)
        if followup_status:
            placeholders = ", ".join("?" for _ in followup_status)
            clauses.append(
                "coalesce((SELECT status FROM followup.states "
                f"WHERE key = followup_key(path, data)), 'new') IN ({placeholders})"
            )
            parameters.extend(followup_status)
        return " AND ".join(clauses) if clauses else "1", parameters

    @staticmethod
    def _records(
        db: sqlite3.Connection, where: str, parameters: Sequence[str | None]
    ) -> list[TranscriptRecord]:
        rows = db.execute(
            "SELECT path, data, "
            "coalesce((SELECT status FROM followup.states "
            "WHERE key = followup_key(path, data)), 'new'), "
            "coalesce((SELECT note FROM followup.states "
            f"WHERE key = followup_key(path, data)), ''), {EFFECTIVE_PRIORITY} "
            f"FROM transcripts WHERE {where}",
            parameters,
        ).fetchall()
        rows.sort(key=lambda row: Path(row[0]))
        records = []
        for _, data, status, note, priority in rows:
            record = TranscriptRecord(**json.loads(data))
            record.followup_status = status
            record.followup_note = note
            record.voicemail_priority = priority
            records.append(record)
        return records

    def _calendar_filters(
        self, db: sqlite3.Connection, query: str, phone: str, gmail_id: str,
        priority_only: bool, date_from: str, date_to: str,
        followup_status: Sequence[str], priority_value: Sequence[str], caller: str,
    ) -> tuple[str, list[str]]:
        where, parameters = self._filters(
            query, "", phone, gmail_id, priority_only, date_from, date_to, followup_status,
            priority_value, caller, expand_phone=bool(phone),
        )
        if caller:
            connected = _connected_caller_numbers(db, {caller})
            db.create_function(
                "match_caller", 2,
                lambda caller_id, phone: bool(_matching_numbers(caller_id, phone) & connected),
            )
        if phone and _normalized_phone_text(phone):
            phone_where, phone_parameters = self._filters("", "", phone)
            seeds: set[str] = set()
            for caller_id, extracted_phone in db.execute(
                "SELECT coalesce(json_extract(data, '$.caller_id'), ''), "
                "coalesce(json_extract(data, '$.extracted_phone'), '') "
                f"FROM transcripts WHERE {phone_where}", phone_parameters,
            ):
                seeds.update(_matching_numbers(caller_id, extracted_phone))
            phone_numbers = _connected_caller_numbers(db, seeds)
            db.create_function(
                "match_phone", 2,
                lambda caller_id, extracted_phone: bool(
                    _matching_numbers(caller_id, extracted_phone) & phone_numbers
                ),
            )
        return where, parameters

    def calendar(
        self, query: str, phone: str, selected_date: datetime.date | None,
        gmail_id: str = "", priority_only: bool = False,
        date_from: str = "", date_to: str = "",
        followup_status: Sequence[str] = (),
        priority_value: Sequence[str] = (),
        caller: str = "",
        all_phone_dates: bool = False,
    ) -> tuple[list[TranscriptRecord], dict[datetime.date | None, int], int]:
        with self._snapshot() as db:
            where, parameters = self._calendar_filters(
                db, query, phone, gmail_id, priority_only, date_from, date_to,
                followup_status, priority_value, caller,
            )
            total = db.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
            counts = {
                datetime.date.fromisoformat(day) if day else None: count
                for day, count in db.execute(
                    f"SELECT calendar_date, COUNT(*) FROM transcripts WHERE {where} "
                    "GROUP BY calendar_date", parameters
                )
            }
            if date_from or date_to or caller or all_phone_dates:
                records = self._records(db, where, parameters)
            else:
                records = self._records(
                    db, f"{where} AND calendar_date IS ?",
                    [*parameters, selected_date.isoformat() if selected_date else None],
                )
            return records, counts, total

    def calendar_message_ids(
        self, query: str, phone: str, selected_date: datetime.date | None,
        gmail_id: str, date_from: str, date_to: str,
        followup_status: Sequence[str], priority_value: Sequence[str],
        caller: str, all_phone_dates: bool,
    ) -> list[str]:
        with self._snapshot() as db:
            where, parameters = self._calendar_filters(
                db, query, phone, gmail_id, False, date_from, date_to,
                followup_status, priority_value, caller,
            )
            date_parameters: list[str | None] = list(parameters)
            if not (date_from or date_to or caller or all_phone_dates):
                where += " AND calendar_date IS ?"
                date_parameters.append(selected_date.isoformat() if selected_date else None)
            return [
                row[0] for row in db.execute(
                    f"SELECT record_id FROM transcripts WHERE {where}", date_parameters,
                )
            ]

    def search(
        self, query: str, date: str, phone: str, gmail_id: str = "",
        priority_only: bool = False, date_from: str = "", date_to: str = "",
        followup_status: Sequence[str] = (),
        priority_value: Sequence[str] = (),
    ) -> list[TranscriptRecord]:
        where, parameters = self._filters(
            query, date, phone, gmail_id, priority_only, date_from, date_to, followup_status,
            priority_value,
        )
        with self._snapshot() as db:
            return self._records(db, where, parameters)

    def get(self, record_id: str) -> TranscriptRecord | None:
        with self._snapshot() as db:
            return self._records_by_id(db, [record_id]).get(record_id)

    def _records_by_id(
        self, db: sqlite3.Connection, record_ids: Sequence[str],
    ) -> dict[str, TranscriptRecord]:
        records = {}
        for start in range(0, len(record_ids), 500):
            batch = record_ids[start:start + 500]
            placeholders = ", ".join("?" for _ in batch)
            if self.events is not None:
                paths = {
                    Path(row[0]).relative_to(self.root)
                    for row in db.execute(
                        f"SELECT path FROM transcripts WHERE record_id IN ({placeholders})",
                        batch,
                    )
                }
                previous_changes = db.total_changes
                self._refresh_paths(db, paths)
                if db.total_changes != previous_changes and "call_history" in {
                    row[1] for row in db.execute("PRAGMA database_list")
                }:
                    self._mark_called_patients(db)
            for record in self._records(db, f"record_id IN ({placeholders})", batch):
                records[record.record_id] = record
        return records

    def records_by_id(self, record_ids: Sequence[str]) -> dict[str, TranscriptRecord]:
        with self._snapshot() as db:
            return self._records_by_id(db, record_ids)

    def direct_phone_records(self, number: str) -> list[TranscriptRecord]:
        with self._snapshot() as db:
            db.create_function("call_history_phone", 1, phone_number)
            return self._records(
                db,
                "call_history_phone(coalesce(json_extract(data, '$.caller_id'), '')) = ? "
                "OR call_history_phone(coalesce(json_extract(data, '$.extracted_phone'), '')) = ?",
                [number, number],
            )

    def count(self) -> int:
        with self._snapshot() as db:
            return db.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]

    def reception_contacts(self) -> dict[str, str]:
        with self._snapshot() as db:
            if "call_history" not in {row[1] for row in db.execute("PRAGMA database_list")}:
                return {}
            outgoing, incoming = self._reception_contact_maps(db)
            return {number: max(outgoing.get(number, ""), incoming.get(number, ""))
                    for number in outgoing.keys() | incoming.keys()}

    def count_range(self, date_from: str, date_to: str) -> int:
        with self._snapshot() as db:
            return db.execute(
                "SELECT count(*) FROM transcripts WHERE calendar_date >= ? AND calendar_date <= ?",
                (date_from, date_to),
            ).fetchone()[0]

    def saved_priority_choices(self) -> list[tuple[str, str]]:
        with self._snapshot() as db:
            return db.execute(
                "SELECT normalized, label FROM followup.priority_choices ORDER BY normalized"
            ).fetchall()

    def configured_priorities(self) -> list[tuple[str, str]]:
        with self._snapshot() as db:
            retired = {
                row[0] for row in db.execute("SELECT normalized FROM followup.retired_priorities")
            }
            choices = {
                _normalize_priority(label): label for label in DEFAULT_PRIORITIES
                if _normalize_priority(label) not in retired
            }
            for value, label in db.execute(
                "SELECT normalized, label FROM followup.priority_choices ORDER BY normalized"
            ):
                choices.setdefault(value, label)
            for (label,) in db.execute(f"SELECT DISTINCT {EFFECTIVE_PRIORITY} FROM transcripts"):
                if label and label.strip():
                    choices.setdefault(_normalize_priority(label), label.strip())
            return sorted(choices.items())

    def add_priority_choice(self, label: str) -> bool:
        with self._snapshot() as db:
            normalized = _normalize_priority(label)
            retired = db.execute(
                "DELETE FROM followup.retired_priorities WHERE normalized = ?", (normalized,)
            ).rowcount
            if not retired and normalized in map(_normalize_priority, DEFAULT_PRIORITIES):
                return False
            inserted = db.execute(
                "INSERT INTO followup.priority_choices (normalized, label) VALUES (?, ?) "
                "ON CONFLICT(normalized) DO NOTHING",
                (normalized, label),
            ).rowcount > 0
            return inserted or bool(retired)

    def remove_priority_choice(self, normalized: str) -> bool:
        with self._snapshot() as db:
            if normalized == "normal":
                raise ValueError("Normal is required as the replacement priority.")
            retired = db.execute(
                "SELECT 1 FROM followup.retired_priorities WHERE normalized = ?", (normalized,)
            ).fetchone()
            exists = normalized in map(_normalize_priority, DEFAULT_PRIORITIES) or db.execute(
                "SELECT 1 FROM followup.priority_choices WHERE normalized = ?", (normalized,)
            ).fetchone() or db.execute(
                f"SELECT 1 FROM transcripts WHERE normalize_priority({EFFECTIVE_PRIORITY}) = ? LIMIT 1",
                (normalized,),
            ).fetchone()
            if retired or not exists:
                return False
            db.execute(
                "INSERT INTO followup.priorities (key, priority) "
                "SELECT DISTINCT followup_key(path, data), 'Normal' FROM transcripts "
                f"WHERE normalize_priority({EFFECTIVE_PRIORITY}) = ? "
                "ON CONFLICT(key) DO UPDATE SET priority = excluded.priority",
                (normalized,),
            )
            db.execute(
                "DELETE FROM followup.priority_choices WHERE normalized = ?", (normalized,)
            )
            db.execute(
                "INSERT INTO followup.retired_priorities (normalized) VALUES (?)", (normalized,)
            )
            return True

    def followup_labels(self) -> dict[str, str]:
        with self._snapshot() as db:
            return {
                **FOLLOWUP_LABELS,
                **dict(db.execute(
                    "SELECT status, label FROM followup.followup_choices ORDER BY normalized"
                )),
            }

    def saved_reports(self) -> list[tuple[int, str]]:
        with self._snapshot() as db:
            return db.execute(
                "SELECT id, name FROM followup.saved_reports ORDER BY name COLLATE NOCASE"
            ).fetchall()

    def save_report(self, name: str, report: str, filters: dict[str, str | list[str]]) -> None:
        with self._snapshot() as db:
            db.execute(
                "INSERT INTO followup.saved_reports (name, report, filters) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET report = excluded.report, filters = excluded.filters",
                (name, report, json.dumps(filters, ensure_ascii=False)),
            )

    def saved_report(self, report_id: int) -> tuple[str, str, dict[str, str | list[str]]] | None:
        with self._snapshot() as db:
            row = db.execute(
                "SELECT name, report, filters FROM followup.saved_reports WHERE id = ?", (report_id,)
            ).fetchone()
        if row is None:
            return None
        return row[0], row[1], json.loads(row[2])

    def delete_saved_report(self, report_id: int) -> bool:
        with self._snapshot() as db:
            return bool(db.execute(
                "DELETE FROM followup.saved_reports WHERE id = ?", (report_id,)
            ).rowcount)

    def report_results(self) -> list[tuple[int, str, str]]:
        with self._snapshot() as db:
            return db.execute(
                "SELECT id, name, saved_at FROM followup.report_results ORDER BY id DESC"
            ).fetchall()

    def report_result(self, result_id: int) -> tuple[str, str, str, list[dict[str, Any]]] | None:
        with self._snapshot() as db:
            row = db.execute(
                "SELECT name, report, saved_at, records FROM followup.report_results WHERE id = ?",
                (result_id,),
            ).fetchone()
        if row is None:
            return None
        return row[0], row[1], row[2], json.loads(row[3])

    def save_report_result(
        self, name: str, report: str, record_ids: list[str],
        previous: list[dict[str, Any]] | None = None,
    ) -> int:
        with self._snapshot() as db:
            current = self._records_by_id(db, record_ids)
            old = {item["record_id"]: item for item in previous or []}
            if any(record_id not in current and record_id not in old for record_id in record_ids):
                raise ValueError("A message is no longer available. Reload the report and try again.")
            labels = {
                **FOLLOWUP_LABELS,
                **dict(db.execute("SELECT status, label FROM followup.followup_choices")),
            }
            records = []
            for record_id in record_ids:
                record = current.get(record_id)
                if record is None:
                    records.append(old[record_id])
                else:
                    item = {
                        key: getattr(record, key) for key in (
                            "record_id", "filename", "voicemail_date", "received_date",
                            "email_date", "source_created", "caller_name", "caller_id",
                            "extracted_phone", "voicemail_priority", "followup_status",
                            "followup_note", "transcript",
                        )
                    }
                    item["followup_label"] = labels.get(record.followup_status, record.followup_status)
                    records.append(item)
            saved_at = datetime.datetime.now().astimezone().isoformat(timespec="microseconds")
            cursor = db.execute(
                "INSERT INTO followup.report_results (name, report, saved_at, records) "
                "VALUES (?, ?, ?, ?)",
                (name, report, saved_at, json.dumps(records, ensure_ascii=False)),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def delete_report_result(self, result_id: int) -> bool:
        with self._snapshot() as db:
            return bool(db.execute(
                "DELETE FROM followup.report_results WHERE id = ?", (result_id,)
            ).rowcount)

    def add_followup_choice(self, label: str) -> bool:
        normalized = label.casefold()
        if normalized in (value.casefold() for value in FOLLOWUP_LABELS.values()):
            return False
        with self._snapshot() as db:
            return db.execute(
                "INSERT INTO followup.followup_choices (status, label, normalized) VALUES (?, ?, ?) "
                "ON CONFLICT(normalized) DO NOTHING",
                (f"custom_{uuid.uuid4().hex}", label, normalized),
            ).rowcount > 0

    def remove_followup_choice(self, status: str) -> bool:
        with self._snapshot() as db:
            if db.execute(
                "SELECT 1 FROM followup.states WHERE status = ? LIMIT 1", (status,)
            ).fetchone():
                raise ValueError("This follow-up is in use. Change those messages before deleting it.")
            return db.execute(
                "DELETE FROM followup.followup_choices WHERE status = ?", (status,)
            ).rowcount > 0

    def remove(self, record: TranscriptRecord) -> None:
        with self._snapshot() as db:
            db.execute("DELETE FROM transcripts WHERE path = ?", (record.path,))
            key = self._followup_key(record.path, json.dumps(asdict(record)))
            if not db.execute(
                "SELECT 1 FROM transcripts WHERE followup_key(path, data) = ? LIMIT 1",
                (key,),
            ).fetchone():
                db.execute("DELETE FROM followup.states WHERE key = ?", (key,))
                db.execute("DELETE FROM followup.called_patient_calls WHERE key = ?", (key,))
                db.execute("DELETE FROM followup.priorities WHERE key = ?", (key,))

    def update_priority(self, record_id: str, priority: str | None) -> bool:
        with self._snapshot() as db:
            if priority and db.execute(
                "SELECT 1 FROM followup.retired_priorities WHERE normalized = ?",
                (_normalize_priority(priority),),
            ).fetchone():
                raise ValueError("This priority has been deleted.")
            row = db.execute(
                "SELECT followup_key(path, data) FROM transcripts WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return False
            if priority is None:
                db.execute("DELETE FROM followup.priorities WHERE key = ?", (row[0],))
            else:
                db.execute(
                    "INSERT INTO followup.priorities (key, priority) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET priority = excluded.priority",
                    (row[0], priority),
                )
            return True

    def update_followup(self, record_id: str, status: str, note: str | None) -> bool:
        with self._snapshot() as db:
            if status not in FOLLOWUP_STATUSES and not db.execute(
                "SELECT 1 FROM followup.followup_choices WHERE status = ?", (status,)
            ).fetchone():
                raise ValueError("Invalid follow-up status.")
            row = db.execute(
                "SELECT followup_key(path, data), data FROM transcripts WHERE record_id = ?",
                (record_id,),
            ).fetchone()
            if row is None:
                return False
            if status in ("new", "in_progress", "called_patient", "patient_called_reception") and (
                "call_history" in {database[1] for database in db.execute("PRAGMA database_list")}
            ):
                business_numbers, incoming = self._followup_call_context(db)
                latest = max(self._latest_followup_calls(
                    db, TranscriptRecord(**json.loads(row[1])), business_numbers, incoming
                ))
                if latest:
                    db.execute(
                        """INSERT INTO followup.called_patient_calls (key, last_start) VALUES (?, ?)
                           ON CONFLICT(key) DO UPDATE SET
                               last_start = max(last_start, excluded.last_start)""",
                        (row[0], latest),
                    )
            if note is None:
                db.execute(
                    "INSERT INTO followup.states (key, status) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET status = excluded.status",
                    (row[0], status),
                )
            else:
                db.execute(
                    "INSERT INTO followup.states (key, status, note) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET status = excluded.status, note = excluded.note",
                    (row[0], status, note),
                )
            return True


def create_app(
    transcript_directory: str,
    username: str,
    password: str,
    source_directory: str | None = None,
    health_token: str = "",
    title: str | None = None,
    max_live_pages: int = 3,
) -> Flask:
    if not username or not password:
        raise WebAppError(
            "Set BUZZ_WEB_USERNAME and BUZZ_WEB_PASSWORD before starting the web app"
        )
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise WebAppError("Web title must be a non-empty string")
    login_title = title if title is not None else "Buzz"
    main_title = title if title is not None else "Buzz transcripts"

    app = Flask(__name__, template_folder="templates")
    app.secret_key = secrets.token_bytes(32)
    app.config.update(
        SESSION_COOKIE_NAME="buzz_session",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        MAX_CONTENT_LENGTH=16 * 1024,
    )
    app.config["TRANSCRIPT_DIRECTORY"] = transcript_directory
    app.config["SOURCE_DIRECTORY"] = source_directory or transcript_directory
    app.config["DELETE_SECRET"] = secrets.token_bytes(32)
    transcript_events = TranscriptEvents(transcript_directory, max_live_pages)
    app.extensions["transcript_events"] = transcript_events
    transcript_events.start()
    ready = False
    try:
        transcript_index = TranscriptIndex(transcript_directory, transcript_events)
        try:
            transcript_index.count()
            call_history = CallHistory(transcript_directory)
            ready = True
        finally:
            if not ready:
                transcript_index.close()
    finally:
        if not ready:
            transcript_events.close()
    weakref.finalize(app, transcript_events.close)
    weakref.finalize(app, transcript_index.close)
    app.extensions["transcript_index"] = transcript_index
    backup_locations = BackupLocations()
    auth_lock = threading.Lock()
    failed_attempts: deque[float] = deque()
    active_sessions: dict[str, float] = {}
    session_lifetime = 8 * 60 * 60

    def authenticated() -> bool:
        token = session.get("auth_id")
        if not isinstance(token, str):
            return False
        now = time.monotonic()
        with auth_lock:
            expiration = active_sessions.get(token, 0)
            if expiration <= now:
                active_sessions.pop(token, None)
                return False
        return True

    @app.before_request
    def require_login() -> Response | None:
        if request.endpoint == "import_calls":
            request.max_content_length = 64 * 1024 * 1024
        elif request.endpoint == "save_report_result":
            request.max_content_length = 4 * 1024 * 1024
            request.max_form_memory_size = 4 * 1024 * 1024
        if request.endpoint in {"login", "static"}:
            return None
        if request.endpoint in {"health", "health_live"} and health_token:
            supplied = request.headers.get("X-Buzz-Health-Token", "")
            if hmac.compare_digest(supplied.encode(), health_token.encode()):
                return None
        if authenticated():
            return None
        if request.path.startswith("/api/") or request.endpoint in {"health", "health_live"}:
            return Response("Authentication required", status=401)
        return redirect(url_for("login"))

    @app.after_request
    def protect_private_responses(response: Response) -> Response:
        if request.method == "POST" and response.status_code < 400 and request.endpoint in {
            "filter_values", "reset_completed_followups", "import_calls", "update_business_lines",
            "update_priority", "add_priority_choice", "remove_priority_choice", "update_followup",
            "delete_transcript",
        }:
            transcript_events.publish()
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/message-events")
    def message_events():
        subscription = transcript_events.subscribe(
            request.remote_addr, request.headers.get("User-Agent", "")
        )
        if subscription is None:
            return Response("Too many live message pages", status=503)
        client, revision = subscription
        token = session.get("auth_id")

        def stream():
            nonlocal revision
            try:
                yield "data: changed\n\n"
                while True:
                    # Keepalives also let the server detect closed connections promptly.
                    next_revision = transcript_events.wait(revision, 1)
                    with auth_lock:
                        if active_sessions.get(token, 0) <= time.monotonic():
                            return
                    if not transcript_events.is_running():
                        app.logger.error("Transcript filesystem watcher stopped unexpectedly")
                        return
                    if next_revision != revision:
                        revision = next_revision
                        yield "data: changed\n\n"
                    else:
                        yield ": keepalive\n\n"
            finally:
                transcript_events.unsubscribe(client)

        response = Response(stream(), mimetype="text/event-stream")
        response.headers["X-Accel-Buffering"] = "no"
        response.call_on_close(lambda: transcript_events.unsubscribe(client))
        return response

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            csrf = session.get("login_csrf")
            if not isinstance(csrf, str):
                csrf = secrets.token_urlsafe(32)
                session["login_csrf"] = csrf
            return render_template(
                "login.html", csrf_token=csrf, title=login_title
            )
        csrf = session.get("login_csrf")
        if (
            not isinstance(csrf, str)
            or not hmac.compare_digest(
                request.form.get("csrf_token", "").encode(), csrf.encode()
            )
        ):
            abort(400)
        now = time.monotonic()
        with auth_lock:
            while failed_attempts and failed_attempts[0] <= now - 300:
                failed_attempts.popleft()
            if len(failed_attempts) >= 5:
                return Response("Too many login attempts. Try again later.", status=429)
            valid = (
                hmac.compare_digest(request.form.get("username", "").encode(), username.encode())
                and hmac.compare_digest(request.form.get("password", "").encode(), password.encode())
            )
            if not valid:
                failed_attempts.append(now)
                return render_template(
                    "login.html", csrf_token=csrf, title=login_title,
                    error="Invalid username or password."
                ), 401
            failed_attempts.clear()
            for token, expiration in list(active_sessions.items()):
                if expiration <= now:
                    del active_sessions[token]
            old_token = session.get("auth_id")
            if isinstance(old_token, str):
                active_sessions.pop(old_token, None)
            token = secrets.token_urlsafe(32)
            active_sessions[token] = now + session_lifetime
        session.clear()
        session["auth_id"] = token
        return redirect(url_for("index"))

    @app.post("/logout")
    def logout():
        token = session.get("auth_id")
        expected = _action_token(app, "global", "logout")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        if isinstance(token, str):
            with auth_lock:
                active_sessions.pop(token, None)
        session.clear()
        return redirect(url_for("login"))

    @app.get("/settings")
    def settings():
        try:
            backup_paths = backup_locations.read()
        except (OSError, sqlite3.Error) as exc:
            raise WebAppError(f"Could not read backup locations: {exc}") from exc
        return render_template(
            "settings.html",
            title=main_title,
            back_url=url_for("index", **_calendar_query_args()),
            calendar_args=_calendar_query_args(),
            transcript_directory=transcript_directory,
            backup_paths=backup_paths,
            backup_paths_token=_action_token(app, "global", "backup-paths"),
            version=VERSION,
            build_version=get_build_version(),
        )

    @app.route("/filter-values", methods=["GET", "POST"])
    def filter_values():
        if request.method == "POST":
            expected = _action_token(app, "global", "filter-values")
            if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
                abort(400)
            category = request.form.get("category", "")
            action = request.form.get("action", "")
            value = request.form.get("value", "").strip()
            if category not in ("priority", "followup") or action not in ("add", "delete"):
                abort(400)
            if not value or len(value) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in value):
                abort(400, description="Value must be 1 to 100 characters without control characters.")
            if action == "add":
                added = (
                    transcript_index.add_priority_choice(value) if category == "priority"
                    else transcript_index.add_followup_choice(value)
                )
                if not added:
                    return Response("This value already exists.", status=409)
                flash("Value added.")
            else:
                try:
                    if category == "priority":
                        removed = transcript_index.remove_priority_choice(_normalize_priority(value))
                    else:
                        if value in FOLLOWUP_STATUSES:
                            return Response("Built-in follow-up values cannot be deleted.", status=400)
                        removed = transcript_index.remove_followup_choice(value)
                except ValueError as exc:
                    return Response(str(exc), status=409)
                if not removed:
                    abort(404)
                flash("Value deleted.")
            return redirect(url_for("filter_values", **_calendar_query_args()))
        return render_template(
            "filter_values.html", title=main_title,
            calendar_args=_calendar_query_args(),
            priorities=transcript_index.configured_priorities(),
            followup_labels=transcript_index.followup_labels(),
            built_in_followups=FOLLOWUP_STATUSES,
            csrf_token=_action_token(app, "global", "filter-values"),
        )

    @app.post("/settings/backup-paths")
    def update_backup_paths():
        expected = _action_token(app, "global", "backup-paths")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        try:
            backup_locations.set_defaults(
                request.form.get("backup_folder", ""), request.form.get("restore_folder", "")
            )
        except ValueError as exc:
            return Response(str(exc), status=400)
        except (OSError, sqlite3.Error) as exc:
            raise WebAppError(f"Could not save backup locations: {exc}") from exc
        flash("Backup locations saved.")
        return redirect(url_for("settings", **_calendar_query_args()))

    @app.route("/settings/followup-reset", methods=["GET", "POST"])
    def reset_completed_followups():
        values = request.form if request.method == "POST" else request.args
        options = {
            "bulk_source": values.get("bulk_source", "completed").strip(),
            "bulk_target": values.get("bulk_target", "new").strip(),
            "bulk_calls": values.get("bulk_calls", "without").strip(),
            "bulk_date_from": values.get("bulk_date_from", "").strip(),
            "bulk_date_to": values.get("bulk_date_to", "").strip(),
        }
        if request.method == "POST":
            expected = _action_token(app, "global", "reset-completed-followup")
            if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
                abort(400)
            if request.form.get("confirm") != "RESET":
                abort(400, description="Enter RESET to confirm.")
        result = None
        error = ""
        if request.method == "POST" or request.args.get("bulk_preview") == "1":
            try:
                result = transcript_index.bulk_update_followups(
                    options["bulk_source"], options["bulk_target"], options["bulk_calls"],
                    options["bulk_date_from"], options["bulk_date_to"],
                    expected_preview=request.form.get("preview", "") if request.method == "POST" else None,
                )
            except ValueError as exc:
                error = str(exc)
            if request.method == "POST" and result is not None:
                labels = transcript_index.followup_labels()
                noun = "follow-up" if result[0] == 1 else "follow-ups"
                flash(f"Updated {result[0]} {noun} to {labels[options['bulk_target']]}.")
                return redirect(url_for("reset_completed_followups", **_calendar_query_args()))
        return render_template(
            "followup_reset.html",
            result=result, error=error, options=options,
            followup_labels=transcript_index.followup_labels(),
            csrf_token=_action_token(app, "global", "reset-completed-followup"),
            calendar_args=_calendar_query_args(),
        ), 400 if error else 200

    @app.get("/metrics")
    def metrics():
        total, size = call_history.metrics()
        return render_template(
            "metrics.html",
            title=main_title,
            back_url=url_for("index", **_calendar_query_args()),
            total=total,
            database_size=f"{size / (1024 * 1024):,.2f} MiB ({size:,} bytes)",
            live_connections=transcript_events.connections(),
            live_connection_limit=transcript_events.max_clients,
        )

    @app.get("/reports")
    def reports():
        selected_report = request.args.get("report", "doctor")
        if selected_report not in ("doctor", "front_desk", "technician"):
            return Response("Invalid report.", status=400)
        followup_labels = transcript_index.followup_labels()
        explicit_followup = "report_followup" in request.args
        try:
            priority, date_from, date_to, followup_status = _message_filters(
                "report_",
                default_followup="technician_required" if selected_report == "technician" else "new",
                followup_values=followup_labels,
            )
        except ValueError as exc:
            return Response(str(exc), status=400)
        report_contacts = request.args.get("report_contacts", "exclude")
        if report_contacts not in ("exclude", "include"):
            return Response("Invalid reception contacts filter.", status=400)
        report_text = request.args.get("report_text", "").strip()
        if len(report_text) > 1000:
            return Response("Transcript text filter is too long.", status=400)
        report_phone = request.args.get("report_phone", "").strip()
        if len(report_phone) > 1000:
            return Response("Phone filter is too long.", status=400)
        report_filters = {
            "report_priority": priority, "report_date_from": date_from,
            "report_date_to": date_to, "report_followup": followup_status or "",
            "report_contacts": report_contacts, "report_text": report_text, "report_phone": report_phone,
        }
        report_navigation_filters = {
            key: value for key, value in report_filters.items()
            if key != "report_followup" or explicit_followup
            if key != "report_contacts" or key in request.args
            if key != "report_text" or value
            if key != "report_phone" or value
        }
        saved_report_name = request.args.get("saved_report_name", "").strip()
        if saved_report_name:
            report_navigation_filters["saved_report_name"] = saved_report_name
        records = sorted(
            transcript_index.search(
                "", "", report_phone,
                date_from=date_from, date_to=date_to,
                followup_status=(
                    [*followup_status, "technician_required"]
                    if explicit_followup and followup_status
                    else () if explicit_followup else ("new", "technician_required")
                ),
                priority_value=priority,
            ),
            key=_record_timestamp, reverse=True,
        )
        if report_text:
            needle = report_text.casefold()
            records = [record for record in records if needle in record.transcript.casefold()]
        priority_values = dict(transcript_index.configured_priorities())
        for value in priority:
            if value.startswith("value:") and value[6:] not in priority_values:
                priority_values[value[6:]] = f"{value[6:]} (not currently present)"
        contacts = transcript_index.reception_contacts() if report_contacts == "exclude" else {}

        def contacted_after(record: TranscriptRecord) -> bool:
            if not contacts:
                return False
            number = phone_number(record.caller_id)
            after = _called_patient_after(record)
            return bool(number and after and contacts.get(number, "") > after.isoformat(sep=" "))

        def selected_status(record: TranscriptRecord) -> bool:
            return not followup_status or record.followup_status in followup_status

        report_groups = (
            ("front_desk", "Front Desk Actions",
             "Messages matching the selected filters." if explicit_followup else "Follow-up status is New.",
             [record for record in records
              if (selected_status(record) if explicit_followup else record.followup_status == "new")
              and not contacted_after(record)]),
            ("doctor", "Doctor Actions",
             ("The transcript contains Rx or prescription as a substring." if explicit_followup else
              "Follow-up status is New and the transcript contains Rx or prescription as a substring."),
             [record for record in records
              if (selected_status(record) if explicit_followup else record.followup_status == "new")
              and re.search(r"rx|prescription", record.transcript, re.IGNORECASE)]),
            ("technician", "Technician Actions",
             "Follow-up status must be Technician Required; the follow-up selection applies to the other reports.",
             [record for record in records if record.followup_status == "technician_required"]),
        )
        return render_template(
            "reports.html", title=main_title, report_groups=report_groups,
            selected_report=selected_report, calendar_args=_calendar_query_args(),
            report_filters=report_filters,
            priority_values=sorted(priority_values.items(), key=_priority_filter_sort_key),
            followup_labels=followup_labels,
            saved_reports=transcript_index.saved_reports(),
            saved_results=transcript_index.report_results(),
            saved_report_name=saved_report_name,
            report_loaded=request.args.get("report_loaded") == "1" and bool(saved_report_name),
            save_report_token=_action_token(app, "global", "save-report"),
            delete_report_token=_action_token(app, "global", "delete-report"),
            save_result_token=_action_token(app, "global", "save-report-result"),
            delete_result_token=_action_token(app, "global", "delete-report-result"),
            reception_configured=bool(
                call_history.business_lines().get("Receptionist")
                or call_history.historical_business_line()
            ),
            reception_calls_imported=bool(call_history.summary()[0]),
            report_tab_args={**_calendar_query_args(), **report_navigation_filters},
            report_return_args={
                "return_report": selected_report,
                **_call_history_return_args(_calendar_query_args()),
                **{f"return_{key}": value for key, value in report_navigation_filters.items()},
            },
            back_url=url_for("index", **_calendar_query_args()),
            record_dates={
                record.record_id: day.isoformat() if day else "undated"
                for record in records for day in [_record_date(record)]
            },
        )

    @app.post("/reports/save")
    def save_report():
        expected = _action_token(app, "global", "save-report")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        name = request.form.get("saved_report_name", "").strip()
        if not name or len(name) > 100 or any(char in name for char in "\0\r\n"):
            return Response("Enter a report name of at most 100 characters.", status=400)
        report = request.form.get("report", "")
        if report not in ("doctor", "front_desk", "technician"):
            return Response("Invalid report.", status=400)
        try:
            priority, date_from, date_to, followup = _message_filters(
                "report_", default_followup="technician_required" if report == "technician" else "new",
                followup_values=transcript_index.followup_labels(), values=request.form,
            )
        except ValueError as exc:
            return Response(str(exc), status=400)
        contacts = request.form.get("report_contacts", "exclude")
        text = request.form.get("report_text", "").strip()
        phone = request.form.get("report_phone", "").strip()
        if contacts not in ("exclude", "include") or len(text) > 1000 or len(phone) > 1000:
            return Response("Invalid report filters.", status=400)
        filters = {
            "report_priority": priority, "report_date_from": date_from, "report_date_to": date_to,
            "report_followup": followup or "", "report_contacts": contacts, "report_text": text,
            "report_phone": phone,
        }
        transcript_index.save_report(name, report, filters)
        flash("Report saved.")
        return redirect(url_for(
            "reports", report=report, saved_report_name=name, **_calendar_query_args(), **filters
        ))

    @app.get("/reports/saved/<int:report_id>")
    def open_saved_report(report_id: int):
        saved = transcript_index.saved_report(report_id)
        if saved is None:
            abort(404)
        name, report, filters = saved
        return redirect(url_for(
            "reports", report=report, saved_report_name=name, report_loaded="1",
            **_calendar_query_args(), **filters
        ))

    @app.post("/reports/saved/<int:report_id>/delete")
    def delete_saved_report(report_id: int):
        expected = _action_token(app, "global", "delete-report")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        if not transcript_index.delete_saved_report(report_id):
            abort(404)
        flash("Saved report deleted.")
        return redirect(url_for("reports", **_calendar_query_args()))

    @app.post("/reports/results")
    def save_report_result():
        expected = _action_token(app, "global", "save-report-result")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        name = request.form.get("result_name", "").strip()
        report = request.form.get("report", "")
        record_ids = request.form.getlist("record_id")
        if not name or len(name) > 100 or any(char in name for char in "\0\r\n"):
            return Response("Enter a result name of at most 100 characters.", status=400)
        if report not in ("doctor", "front_desk", "technician"):
            return Response("Invalid report.", status=400)
        if len(set(record_ids)) != len(record_ids) or any(
            not re.fullmatch(r"[0-9a-f]{16}", record_id) for record_id in record_ids
        ):
            return Response("Invalid result messages.", status=400)
        try:
            result_id = transcript_index.save_report_result(name, report, record_ids)
        except ValueError as exc:
            return Response(str(exc), status=409)
        return redirect(url_for("report_result", result_id=result_id, **_report_page_args(report)))

    @app.get("/reports/results/<int:result_id>")
    def report_result(result_id: int):
        result = transcript_index.report_result(result_id)
        if result is None:
            return abort(404)
        name, report, saved_at, records = result
        current = transcript_index.records_by_id([item["record_id"] for item in records])
        report_page_args = _report_page_args(report)
        return render_template(
            "report_result.html", result_id=result_id, name=name, report=report,
            saved_at=saved_at, records=records, current=current,
            followup_labels=transcript_index.followup_labels(),
            report_page_args=report_page_args,
            report_return_args={
                "return_report": report_page_args["report"], "return_snapshot": str(result_id),
                **_call_history_return_args(_calendar_query_args()),
                **{f"return_{key}": report_page_args[key] for key in REPORT_FILTER_KEYS
                   if key in report_page_args},
            },
            record_dates={
                record_id: day.isoformat() if day else "undated"
                for record_id, record in current.items() for day in [_record_date(record)]
            },
            save_result_token=_action_token(app, "global", "save-report-result"),
        )

    @app.post("/reports/results/<int:result_id>/update")
    def update_report_result(result_id: int):
        expected = _action_token(app, "global", "save-report-result")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        result = transcript_index.report_result(result_id)
        if result is None:
            return abort(404)
        name, report, _, records = result
        new_id = transcript_index.save_report_result(
            name, report, [item["record_id"] for item in records], records,
        )
        return redirect(url_for("report_result", result_id=new_id, **_report_page_args(report)))

    @app.post("/reports/results/<int:result_id>/delete")
    def delete_report_result(result_id: int):
        expected = _action_token(app, "global", "delete-report-result")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        if not transcript_index.delete_report_result(result_id):
            abort(404)
        flash("Saved result deleted.")
        return redirect(url_for("reports", **_calendar_query_args()))

    @app.get("/insights")
    def insights():
        today = datetime.date.today()
        if "from_date" in request.args or "to_date" in request.args:
            date_from = request.args.get("from_date", "").strip()
            date_to = request.args.get("to_date", "").strip()
        else:
            date_from = today.replace(day=1).isoformat()
            date_to = today.isoformat()
        grouping = request.args.get("group_by", "daily")
        try:
            if not date_from or not date_to:
                raise ValueError("Enter both the start and end dates.")
            start = _parse_calendar_date(date_from)
            end = _parse_calendar_date(date_to)
            if date_from > date_to:
                raise ValueError("Start date must not be after end date.")
            if grouping not in ("daily", "monthly"):
                raise ValueError("Select daily or monthly grouping.")
        except ValueError as exc:
            return Response(str(exc), status=400)

        auto = call_history.autoattendant_metrics(date_from, date_to)
        historical = call_history.historical_incoming_calls(date_from, date_to)
        voicemail_calls, _ = call_history.voicemail_call_metrics(None, date_from, date_to)
        voicemail_routes = call_history.voicemail_route_metrics(date_from, date_to)
        distribution = call_history.call_distribution(date_from, date_to)
        distribution_colors = {
            "Outgoing · receptionist": "#8fb7ff",
            "Outgoing · fax line": "#cbb1fb",
            "Outgoing · other or unconfigured": "#9eacb8",
            "Autoattendant only": "#62dbc0",
            "Autoattendant → voicemail": "#3fae91",
            "Receptionist Answered call (Positive duration)": "#a9c7ff",
            "Receptionist · missed without matched voicemail": "#f18f9b",
            "Receptionist → voicemail": "#e36c83",
            "Receptionist · outcome unknown": "#d2b4ff",
            "Incoming · route unknown": "#f7c77f",
            "Incoming · fax line": "#b18bd8",
            "Incoming · other or unconfigured": "#9eacb8",
        }
        incoming_labels = (
            "Autoattendant only", "Autoattendant → voicemail",
            "Receptionist Answered call (Positive duration)",
            "Receptionist → voicemail", "Receptionist · missed without matched voicemail",
            "Receptionist · outcome unknown",
            "Incoming · route unknown", "Incoming · fax line", "Incoming · other or unconfigured",
        )
        outgoing_labels = (
            "Outgoing · receptionist", "Outgoing · fax line", "Outgoing · other or unconfigured",
        )

        def chart(labels: tuple[str, ...]) -> tuple[list[tuple[str, int, str]], int, str]:
            parts = [(label, distribution.counts[label], distribution_colors[label])
                     for label in labels]
            total = sum(count for _, count, _ in parts)
            slices = []
            position = 0.0
            if total:
                for _, count, color in parts:
                    end_position = position + count * 100 / total
                    slices.append(f"{color} {position:.4f}% {end_position:.4f}%")
                    position = end_position
            return parts, total, f"conic-gradient({', '.join(slices)})" if slices else "#314652"

        incoming_parts, incoming_chart_total, incoming_gradient = chart(incoming_labels)
        outgoing_parts, outgoing_chart_total, outgoing_gradient = chart(outgoing_labels)
        receptionist_configured = bool(call_history.business_lines().get("Receptionist"))
        period_count = ((end - start).days + 1 if grouping == "daily" else
                        (end.year - start.year) * 12 + end.month - start.month + 1)
        trend_limit = 3660 if grouping == "daily" else 1200
        trend = None
        if period_count <= trend_limit:
            daily = call_history.daily_call_metrics(date_from, date_to)
            trend = _call_activity_trend(daily, voicemail_routes.missed_by_day, start, end, grouping)
        fax = call_history.fax_metrics(date_from, date_to)
        timelines = call_history.recent_autoattendant_calls(date_from, date_to)
        route_parts = []
        missed = voicemail_routes.missed
        missed_historical = voicemail_routes.missed_historical
        missed_transferred = voicemail_routes.missed_transferred
        receptionist_outcomes_available = (
            auto is not None and missed_transferred is not None
            and 0 <= missed_transferred <= auto[1]
        )
        missed_chart_available = (
            missed is not None
            and ((historical is None and missed_historical is None)
                 or (historical is not None and missed_historical is not None
                     and 0 <= missed_historical <= historical))
            and ((auto is None and missed_transferred is None)
                 or (auto is not None and missed_transferred is not None
                     and 0 <= missed_transferred <= auto[1]))
            and missed == (missed_historical or 0) + (missed_transferred or 0)
        )
        if historical is not None:
            if missed_chart_available and missed_historical is not None:
                route_parts.append(("Previous receptionist line (not identified as missed)",
                                    historical - missed_historical, "#f7c77f"))
            else:
                route_parts.append(("Previous receptionist line", historical, "#f7c77f"))
        if auto is not None:
            route_parts.append(("Autoattendant only", auto[0], "#62dbc0"))
            if missed_transferred is not None and missed_chart_available:
                route_parts.append(("Autoattendant → receptionist (not identified as missed)",
                                    auto[1] - missed_transferred, "#8fb7ff"))
            else:
                route_parts.append(("Autoattendant → receptionist", auto[1], "#8fb7ff"))
        if missed is not None and missed_chart_available:
            route_parts.append(("Missed calls", missed, "#f18f9b"))
        route_total = sum(part[1] for part in route_parts)
        fax_total = sum(fax) if fax is not None else None
        activity_max = max(1, voicemail_calls, fax_total or 0)
        calendar_args = _calendar_query_args()
        return render_template(
            "insights.html",
            title=main_title,
            back_url=url_for("index", **calendar_args),
            calendar_args=calendar_args,
            call_history_return_args=_call_history_return_args(calendar_args),
            date_from=date_from,
            date_to=date_to,
            grouping=grouping,
            trend=trend,
            trend_limit=trend_limit,
            route_parts=route_parts,
            route_total=route_total,
            route_complete=auto is not None and historical is not None,
            missed_chart_available=missed_chart_available,
            receptionist_outcomes_available=receptionist_outcomes_available,
            distribution=distribution,
            incoming_parts=incoming_parts,
            incoming_chart_total=incoming_chart_total,
            incoming_total=incoming_chart_total,
            incoming_gradient=incoming_gradient,
            outgoing_parts=outgoing_parts,
            outgoing_chart_total=outgoing_chart_total,
            outgoing_gradient=outgoing_gradient,
            receptionist_configured=receptionist_configured,
            auto=auto,
            historical=historical,
            voicemail_calls=voicemail_calls,
            voicemail_routes=voicemail_routes,
            transcribed=transcript_index.count_range(date_from, date_to),
            fax=fax,
            fax_total=fax_total,
            voicemail_width=voicemail_calls * 100 / activity_max,
            fax_width=(fax_total or 0) * 100 / activity_max,
            timelines=timelines,
            summary=call_history.summary(),
        )

    @app.get("/api/message-ids")
    def message_ids():
        return index(message_ids_only=True)

    @app.get("/")
    def index(message_ids_only: bool = False):
        query = request.args.get("q", "").strip().lower()
        date = request.args.get("date", "").strip() or datetime.date.today().isoformat()
        phone = request.args.get("phone", "").strip()
        phone_day = bool(phone and request.args.get("phone_day") == "1")
        all_phone_dates = bool(phone and not phone_day)
        gmail_id = request.args.get("gmail_id", "").strip().lower()
        sort_order = request.args.get("sort", "newest").strip().lower()
        followup_labels = transcript_index.followup_labels()
        try:
            caller = request.args.get("caller", "").strip()
            if caller:
                caller = _caller_number(caller)
                if not caller:
                    raise ValueError("Invalid caller ID.")
            priority, date_from, date_to, followup_status = _message_filters(
                followup_values=followup_labels
            )
            selected_date = None if date == "undated" else _parse_calendar_date(date)
            month = request.args.get("month", "").strip()
            if month:
                if not re.fullmatch(r"\d{4}-\d{2}", month):
                    raise ValueError("Month must be in YYYY-MM format.")
                month_date = _parse_calendar_date(f"{month}-01")
            else:
                month_date = (selected_date or datetime.date.today()).replace(day=1)
                month = f"{month_date.year:04d}-{month_date.month:02d}"
        except ValueError as exc:
            return Response(str(exc), status=400)

        if message_ids_only:
            return jsonify(transcript_index.calendar_message_ids(
                query, phone, selected_date, gmail_id, date_from, date_to,
                followup_status, priority, caller, all_phone_dates,
            ))
        records, date_counts, total = transcript_index.calendar(
            query, phone, selected_date, gmail_id, False, date_from, date_to,
            followup_status, priority, caller, all_phone_dates,
        )
        filter_args = {
            key: value for key, value in (
                ("priority", priority),
                ("date_from", date_from), ("date_to", date_to),
                ("followup", followup_status),
                ("caller", caller),
                ("phone_day", "1" if phone_day else ""),
            ) if value
        }
        day_filter_args = {
            key: value for key, value in (
                ("priority", priority), ("followup", followup_status),
                ("phone_day", "1" if phone else ""),
            ) if value
        }
        if request.args.get("find_latest") == "1":
            if (query or phone or gmail_id or priority or followup_status) and not (
                date_from or date_to
            ):
                matching_dates = [day for day in date_counts if day is not None]
                if matching_dates:
                    latest = max(matching_dates)
                    date = latest.isoformat()
                    month = date[:7]
                elif date_counts.get(None):
                    date = "undated"
            return redirect(url_for(
                "index", date=date, month=month, q=query, phone=phone,
                gmail_id=gmail_id, sort=sort_order, **filter_args,
            ))
        if caller:
            groups = (
                [sorted(records, key=_record_timestamp, reverse=sort_order != "oldest")]
                if records else []
            )
        else:
            groups = _group_caller_records(records, sort_order, all_dates=all_phone_dates)
        filtered = [record for group in groups for record in group]
        weeks = [
            [
                datetime.date(month_date.year, month_date.month, day) if day else None
                for day in week
            ]
            for week in calendar.Calendar(firstweekday=6).monthdayscalendar(
                month_date.year, month_date.month
            )
        ]
        priority_values = transcript_index.configured_priorities()
        saved_priority_choices = transcript_index.saved_priority_choices()
        edit_priorities = dict(priority_values)
        filter_priorities = dict(priority_values)
        for value, label in saved_priority_choices:
            filter_priorities.setdefault(value, label)
        for selected in priority:
            if selected.startswith("value:"):
                filter_priorities.setdefault(selected[6:], f"{selected[6:]} (not currently present)")
        priority_values = sorted(filter_priorities.items(), key=_priority_filter_sort_key)
        business_lines = call_history.business_lines()
        return render_template(
            "transcripts.html",
            title=main_title,
            records=filtered,
            groups=groups,
            caller=caller,
            all_phone_dates=all_phone_dates,
            phone_day=phone_day,
            day_filter_args=day_filter_args,
            query=query,
            date=date,
            month=month,
            month_date=month_date,
            weeks=weeks,
            date_counts=date_counts,
            gmail_id=gmail_id,
            previous_month=_adjacent_month(month_date, -1),
            next_month=_adjacent_month(month_date, 1),
            phone=phone,
            sort_order=sort_order,
            priority=priority,
            priority_values=priority_values,
            edit_priorities=list(edit_priorities.items()),
            saved_priority_choices=saved_priority_choices,
            priority_management_enabled=PRIORITY_MANAGEMENT_ENABLED,
            date_from=date_from,
            date_to=date_to,
            followup_status=followup_status,
            followup_labels=followup_labels,
            filter_args=filter_args,
            message_filter_args={**filter_args, **_report_return_args()},
            call_history_return_args=_call_history_return_args({
                **_calendar_query_args(), "date": date, "month": month,
            }, _report_return_args()),
            total=total,
            call_history_numbers={
                record.record_id: _call_history_number(record, business_lines)
                for record in filtered
            },
            call_history_caller_numbers={
                record.record_id: next(
                    (number for label, number in _call_history_numbers(record, business_lines)
                     if label == "Caller ID"),
                    "",
                )
                for record in filtered
            },
            business_lines_configured=bool(business_lines),
            followup_tokens={
                record.record_id: _action_token(app, record.record_id, "followup")
                for record in filtered
            },
            priority_tokens={
                record.record_id: _action_token(app, record.record_id, "priority")
                for record in filtered
            },
            priority_choices_token=_action_token(app, "global", "priority-choices"),
            reprocess_token=_action_token(app, "global", "reprocess"),
            logout_token=_action_token(app, "global", "logout"),
            report_return_args=_report_return_args(),
            report_calendar_args=_report_calendar_args(),
        )

    @app.get("/transcript/<record_id>")
    def transcript_detail(record_id: str):
        record = transcript_index.get(record_id)
        if record is None:
            return abort(404)
        call_sort_order = _call_history_sort_order()
        business_lines = call_history.business_lines()
        related_call_groups = [
            (
                label, number,
                sorted(
                    call_history.search(number),
                    key=lambda call: call_timestamp(call["Start time"]),
                    reverse=call_sort_order == "newest",
                ),
            )
            for label, number in _call_history_numbers(record, business_lines)
        ]
        calendar_args = _calendar_query_args()
        call_history_calendar_args = _call_history_calendar_args() or calendar_args
        return render_template(
            "transcript_detail.html",
            record=record,
            call_sort_order=call_sort_order,
            business_lines_configured=bool(business_lines),
            related_call_groups=related_call_groups,
            delete_token=_delete_token(app, record.record_id),
            reprocess_token=_action_token(
                app, record.record_id, "reprocess"
            ),
            gmail_message_id=record.gmail_message_id,
            calendar_args=calendar_args,
            call_history_return_args=_call_history_navigation_args(call_history_calendar_args)
            if request.args.get("call_history_phone") else
            _call_history_return_args(call_history_calendar_args, _report_return_args()),
            report_return_args=_report_return_args(),
            report_calendar_args=_report_calendar_args(),
            message_return=request.args.get("message_return") == "1",
            message_calendar_args={**calendar_args, **_report_return_args()},
            followup_labels=transcript_index.followup_labels(),
        )

    @app.get("/calls")
    def calls():
        submitted_number = request.args.get("phone", "")
        raw_number = submitted_number.strip()
        call_sort_order = _call_history_sort_order()
        number = phone_number(raw_number)
        phone_error = "Enter a valid phone number." if submitted_number and not number else ""
        if phone_error:
            raw_number = submitted_number
        business_lines = call_history.business_lines()
        events: list[tuple[datetime.datetime, str, Any]] = []
        voicemail_matches = {}
        if number:
            matching_records = transcript_index.direct_phone_records(number)
            calls = _calls_without_matching_voicemails(call_history.search(number), matching_records)
            events.extend(
                (call_timestamp(call["Start time"]), "call", call)
                for call in calls
            )
            for record in matching_records:
                sources = []
                if phone_number(record.caller_id) == number:
                    sources.append("Caller ID")
                if phone_number(record.extracted_phone) == number:
                    sources.append("transcript phone")
                voicemail_matches[record.record_id] = " and ".join(sources)
            events.extend(
                (_record_timestamp(record), "voicemail", record)
                for record in matching_records
            )
            events.sort(key=lambda event: event[0], reverse=call_sort_order == "newest")
            events.sort(key=lambda event: event[0] == datetime.datetime.min)
        calendar_args = _call_history_calendar_args()
        return render_template(
            "call_history.html",
            phone=raw_number, events=events, voicemail_matches=voicemail_matches,
            phone_error=phone_error,
            call_sort_order=call_sort_order,
            calendar_args=calendar_args,
            message_return_args={**calendar_args, **_call_history_report_args()},
            call_history_return_args=_call_history_navigation_args(calendar_args),
            return_message=_return_message(),
            business_lines=business_lines,
            business_line_labels=BUSINESS_LINE_LABELS,
            historical_business_line=call_history.historical_business_line(),
            summary=call_history.summary(),
            import_token=_action_token(app, "global", "import-calls"),
            business_token=_action_token(app, "global", "business-lines"),
        ), 400 if phone_error else 200

    @app.post("/calls/import")
    def import_calls():
        expected = _action_token(app, "global", "import-calls")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        uploaded = request.files.get("csv")
        if uploaded is None or not uploaded.filename:
            return Response("Choose a Bell CSV file.", status=400)
        try:
            added, total = call_history.import_csv(uploaded.read())
        except ValueError as exc:
            return Response(str(exc), status=400)
        transcript_index.count()
        flash(f"Imported {added} new call records from {total} rows.")
        return redirect(url_for("calls", **_call_history_navigation_args(_call_history_calendar_args())))

    @app.post("/calls/business-lines")
    def update_business_lines():
        expected = _action_token(app, "global", "business-lines")
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), expected.encode()):
            abort(400)
        try:
            history = None
            if "historical_number" in request.form or "activation_date" in request.form:
                history = {
                    "number": request.form.get("historical_number", ""),
                    "activation_date": request.form.get("activation_date", ""),
                }
            call_history.save_business_lines({
                label: request.form.get(label, "") for label in BUSINESS_LINE_LABELS
            }, history)
        except ValueError as exc:
            return Response(str(exc), status=400)
        flash("Business lines saved.")
        return redirect(url_for("calls", **_call_history_navigation_args(_call_history_calendar_args())))

    @app.post("/transcript/<record_id>/priority")
    def update_priority(record_id: str):
        expected = _action_token(app, record_id, "priority")
        if not hmac.compare_digest(
            request.form.get("priority_token", "").encode(), expected.encode()
        ):
            abort(400)
        action = request.form.get("action", "")
        priority = request.form.get("priority")
        choice = request.form.get("priority_choice")
        if action == "reset" or (action == "save" and choice == "reset"):
            priority = None
        elif action == "save":
            if choice is not None:
                if not choice.startswith("value:"):
                    abort(400)
                priority = choice.removeprefix("value:")
            if priority is None:
                abort(400)
            priority = priority.strip()
            if len(priority) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in priority):
                abort(400)
        else:
            abort(400)
        try:
            if not transcript_index.update_priority(record_id, priority):
                abort(404)
        except ValueError as exc:
            return Response(str(exc), status=409)
        if request.form.get("return_to") == "index":
            return redirect(url_for("index", **_calendar_query_args(), **_report_return_args()))
        return redirect(url_for("transcript_detail", record_id=record_id, **_calendar_query_args()))

    @app.post("/priority-choices/add")
    def add_priority_choice():
        expected = _action_token(app, "global", "priority-choices")
        if not hmac.compare_digest(
            request.form.get("priority_choices_token", "").encode(), expected.encode()
        ):
            abort(400)
        label = request.form.get("choice", "").strip()
        if not label or len(label) > 100 or any(ord(char) < 32 or ord(char) == 127 for char in label):
            abort(400, description="Priority must be 1 to 100 characters without control characters.")
        if not transcript_index.add_priority_choice(label):
            abort(409, description="This priority already exists.")
        return redirect(url_for("index", **_calendar_query_args()))

    @app.post("/priority-choices/remove")
    def remove_priority_choice():
        expected = _action_token(app, "global", "priority-choices")
        if not hmac.compare_digest(
            request.form.get("priority_choices_token", "").encode(), expected.encode()
        ):
            abort(400)
        normalized = _normalize_priority(request.form.get("choice", ""))
        try:
            if not normalized or not transcript_index.remove_priority_choice(normalized):
                abort(404)
        except ValueError as exc:
            return Response(str(exc), status=400)
        return redirect(url_for("index", **_calendar_query_args()))

    @app.post("/transcript/<record_id>/followup")
    def update_followup(record_id: str):
        expected = _action_token(app, record_id, "followup")
        if not hmac.compare_digest(
            request.form.get("followup_token", "").encode(), expected.encode()
        ):
            abort(400)
        status = request.form.get("status", "")
        note = request.form.get("note")
        if note is not None and len(note) > 2000:
            abort(400)
        try:
            if not transcript_index.update_followup(record_id, status, note):
                abort(404)
        except ValueError as exc:
            return Response(str(exc), status=400)
        if request.form.get("return_to") == "detail":
            return redirect(url_for("transcript_detail", record_id=record_id, **_calendar_query_args()))
        return redirect(url_for("index", **_calendar_query_args(), **_report_return_args()))

    @app.get("/transcript/<record_id>/attachment")
    def transcript_attachment(record_id: str):
        record = transcript_index.get(record_id)
        if record is None:
            return abort(404, description="Original Gmail attachment is unavailable.")
        filename = record.gmail_attachment_filename
        if not filename:
            return abort(404, description="Original Gmail attachment is unavailable.")
        try:
            service = create_gmail_service(allow_interactive=False)
            data = get_message_attachment(service, record.gmail_message_id, filename)
        except GmailError:
            app.logger.exception("Could not retrieve the original Gmail attachment")
            return abort(502, description="Could not retrieve the original Gmail attachment. "
                         "Check Gmail authorization and server logs.")
        if data is None:
            return abort(404, description="Original Gmail attachment was not found.")

        response = send_file(
            io.BytesIO(data),
            mimetype=(
                {".aac": "audio/aac", ".flac": "audio/flac", ".m4b": "audio/mp4"}
                .get(Path(filename).suffix.lower())
                or mimetypes.guess_type(filename)[0]
                or "application/octet-stream"
            ),
            as_attachment=False,
            download_name=filename,
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @lru_cache(maxsize=256)
    def gmail_recording_duration(message_id: str, filename: str) -> str:
        service = create_gmail_service(allow_interactive=False)
        data = get_message_attachment(service, message_id, filename)
        if data is None:
            raise _VoicemailAttachmentNotFound("Gmail attachment not found")
        with tempfile.TemporaryDirectory(prefix="buzz-voicemail-duration-") as directory:
            path = Path(directory) / filename
            path.write_bytes(data)
            return _recording_duration(path)

    @lru_cache(maxsize=256)
    def local_recording_duration(
        path: Path, signature: tuple[int, int, int, str, str],
    ) -> str:
        duration = _recording_duration(path)
        if TranscriptIndex._signature(path) != signature:
            raise WebAppError("Recording changed while reading its duration")
        return duration

    def duration_for_record(record: TranscriptRecord) -> tuple[str | None, int]:
        try:
            try:
                path = _source_audio_path(app.config["SOURCE_DIRECTORY"], record.source_file)
            except WebAppError:
                if not record.gmail_attachment_filename:
                    raise
                app.logger.warning("Local voicemail recording is not accessible; trying Gmail")
                path = None
            if path is not None:
                return local_recording_duration(path, TranscriptIndex._signature(path)), 200
            if record.gmail_attachment_filename:
                return gmail_recording_duration(
                    record.gmail_message_id, record.gmail_attachment_filename
                ), 200
            return None, 404
        except _VoicemailAttachmentNotFound:
            return None, 404
        except (GmailError, OSError, WebAppError, subprocess.SubprocessError, ValueError, TypeError):
            app.logger.warning("Could not read voicemail recording duration", exc_info=True)
            return None, 502

    @app.get("/transcript/<record_id>/duration")
    def transcript_duration(record_id: str):
        record = transcript_index.get(record_id)
        if record is None:
            return abort(404, description="Voicemail recording is unavailable.")
        duration, status = duration_for_record(record)
        if status == 404:
            return abort(404, description="Voicemail recording is unavailable.")
        if status != 200:
            return abort(502, description="Could not read voicemail recording duration.")
        return jsonify(duration=duration)

    @app.get("/api/transcript-durations")
    def transcript_durations():
        record_ids = request.args.getlist("record_id")
        if not record_ids or len(record_ids) > 25 or any(
            not re.fullmatch(r"[0-9a-f]{16}", record_id) for record_id in record_ids
        ):
            return Response("Provide 1 to 25 valid transcript IDs.", status=400)
        records = transcript_index.records_by_id(record_ids)
        return jsonify({
            record_id: duration_for_record(records[record_id])[0] if record_id in records else None
            for record_id in dict.fromkeys(record_ids)
        })

    @app.post("/transcript/<record_id>/delete")
    def delete_transcript(record_id: str):
        record = transcript_index.get(record_id)
        if record is None:
            return abort(404)

        submitted_token = request.form.get("delete_token", "")
        expected_token = _delete_token(app, record.record_id)
        if (
            request.form.get("confirm") != "DELETE"
            or not hmac.compare_digest(submitted_token, expected_token)
        ):
            abort(400)

        transcript_path = _safe_transcript_path(
            transcript_directory, record.path
        )
        source_path = _source_audio_path(
            app.config["SOURCE_DIRECTORY"],
            record.source_file,
        )
        try:
            if source_path and source_path != transcript_path:
                source_path.unlink(missing_ok=True)
            transcript_path.unlink()
            transcript_index.remove(record)
        except OSError as exc:
            raise WebAppError(
                f"Could not delete transcript '{transcript_path}': {exc}"
            ) from exc
        return redirect(url_for("index", **_calendar_query_args()))

    @app.post("/reprocess")
    def reprocess_gmail_message():
        submitted_token = request.form.get("reprocess_token", "")
        expected_token = _action_token(app, "global", "reprocess")
        message_id = request.form.get("message_id", "").strip()
        if (
            request.form.get("confirm") != "REPROCESS"
            or not hmac.compare_digest(submitted_token, expected_token)
        ):
            abort(400)

        try:
            write_reprocess_request(transcript_directory, message_id)
        except (OSError, ValueError) as exc:
            raise WebAppError(
                f"Could not queue Gmail reprocessing: {exc}"
            ) from exc
        return redirect(url_for("index", **_calendar_query_args()))

    @app.post("/transcript/<record_id>/reprocess")
    def reprocess_transcript(record_id: str):
        record = transcript_index.get(record_id)
        if record is None:
            return abort(404)

        submitted_token = request.form.get("reprocess_token", "")
        expected_token = _action_token(app, record.record_id, "reprocess")
        if (
            request.form.get("confirm") != "REPROCESS"
            or not hmac.compare_digest(submitted_token, expected_token)
            or not record.gmail_message_id
        ):
            abort(400)

        try:
            write_reprocess_request(
                transcript_directory,
                record.gmail_message_id,
            )
        except (OSError, ValueError) as exc:
            raise WebAppError(
                f"Could not queue Gmail reprocessing: {exc}"
            ) from exc
        return redirect(url_for("index", **_calendar_query_args()))

    @app.get("/api/transcripts")
    def transcript_api():
        query = request.args.get("q", "").strip().lower()
        date = request.args.get("date", "").strip()
        phone = request.args.get("phone", "").strip()
        gmail_id = request.args.get("gmail_id", "").strip().lower()
        sort_order = request.args.get("sort", "newest").strip().lower()
        try:
            priority, date_from, date_to, followup_status = _message_filters(
                followup_values=transcript_index.followup_labels()
            )
        except ValueError as exc:
            return Response(str(exc), status=400)
        filtered = transcript_index.search(
            query, date, phone, gmail_id, False, date_from, date_to,
            followup_status, priority,
        )
        filtered = _sort_records(filtered, sort_order)
        return jsonify([_record_to_dict(record) for record in filtered])

    @app.get("/health")
    def health():
        memory = current_memory_usage()
        return jsonify(
            {
                "status": "ok",
                "transcript_directory": transcript_directory,
                "transcript_count": transcript_index.count(),
                "memory": memory,
            }
        )

    @app.get("/health/live")
    def health_live():
        if not Path(transcript_directory).is_dir():
            return jsonify({"status": "unavailable"}), 503
        return jsonify({"status": "ok"})

    return app


def _call_history_sort_order() -> str:
    value = request.args.get("call_sort", "newest")
    if value not in ("newest", "oldest"):
        abort(400, description="Invalid call history sort order.")
    return value


CALENDAR_QUERY_KEYS = (
    "date", "month", "q", "phone", "gmail_id", "sort",
    "priority", "date_from", "date_to", "followup",
    "caller", "phone_day",
)


def _query_arg(key: str) -> str | list[str]:
    values = request.args.getlist(key)
    return values[0] if len(values) == 1 else values


def _calendar_query_args() -> dict[str, str | list[str]]:
    return {
        key: _query_arg(key)
        for key in CALENDAR_QUERY_KEYS
        if key in request.args
    }


def _call_history_calendar_args() -> dict[str, str | list[str]]:
    return {
        key: _query_arg(f"return_{key}")
        for key in CALENDAR_QUERY_KEYS
        if f"return_{key}" in request.args
    }


def _call_history_return_args(
    calendar_args: dict[str, str | list[str]],
    report_args: dict[str, str | list[str]] | None = None,
) -> dict[str, str | list[str]]:
    return {
        **{f"return_{key}": value for key, value in calendar_args.items()},
        **{f"report_context_{key}": value for key, value in (report_args or {}).items()},
    }


def _call_history_report_args() -> dict[str, str | list[str]]:
    if request.args.get("report_context_return_report") not in ("doctor", "front_desk", "technician"):
        return {}
    keys = (
        "return_report", "return_message", "return_snapshot",
        *(f"return_{key}" for key in CALENDAR_QUERY_KEYS),
        *(f"return_{key}" for key in REPORT_FILTER_KEYS),
    )
    return {
        key: _query_arg(f"report_context_{key}")
        for key in keys if f"report_context_{key}" in request.args
    }


def _return_message() -> str:
    message = request.args.get("return_message", "")
    return message if re.fullmatch(r"[0-9a-f]{16}", message) else ""


def _call_history_navigation_args(
    calendar_args: dict[str, str | list[str]],
) -> dict[str, str | list[str]]:
    args = _call_history_return_args(calendar_args, _call_history_report_args())
    if message := _return_message():
        args["return_message"] = message
    return args


def _report_return_args() -> dict[str, str | list[str]]:
    report = request.args.get("return_report", "")
    if report not in ("doctor", "front_desk", "technician"):
        return {}
    args = {"return_report": report, **_call_history_return_args(_call_history_calendar_args())}
    snapshot = request.args.get("return_snapshot", "")
    if re.fullmatch(r"[1-9][0-9]{0,18}", snapshot):
        args["return_snapshot"] = snapshot
    for key in REPORT_FILTER_KEYS:
        if f"return_{key}" in request.args:
            args[f"return_{key}"] = _query_arg(f"return_{key}")
    if message := _return_message():
        args["return_message"] = message
    return args


REPORT_FILTER_KEYS = (
    "report_priority", "report_date_from", "report_date_to", "report_followup", "report_contacts",
    "report_text", "report_phone", "saved_report_name",
)


def _report_page_args(default_report: str) -> dict[str, str | list[str]]:
    report = request.args.get("report", default_report)
    if report not in ("doctor", "front_desk", "technician"):
        abort(400, description="Invalid report.")
    return {
        "report": report, **_calendar_query_args(),
        **{key: _query_arg(key) for key in REPORT_FILTER_KEYS if key in request.args},
    }


def _report_calendar_args() -> dict[str, str | list[str]]:
    return {
        **_call_history_calendar_args(),
        **{key: _query_arg(f"return_{key}") for key in REPORT_FILTER_KEYS
           if f"return_{key}" in request.args},
    }


def _message_filters(
    prefix: str = "", default_followup: str = "",
    followup_values: Iterable[str] = FOLLOWUP_STATUSES,
    values: MultiDict[str, str] | None = None,
) -> tuple[list[str], str, str, list[str]]:
    args = request.args if values is None else values
    priorities = []
    for raw in args.getlist(f"{prefix}priority"):
        priority = raw.strip()
        if priority.startswith("value:") and _normalize_priority(priority[6:]):
            priority = "value:" + _normalize_priority(priority[6:])
        elif priority not in ("", "high", "missing"):
            raise ValueError("Invalid priority filter.")
        if priority and priority not in priorities:
            priorities.append(priority)
    date_from = args.get(f"{prefix}date_from", "").strip()
    date_to = args.get(f"{prefix}date_to", "").strip()
    if date_from:
        _parse_calendar_date(date_from)
    if date_to:
        _parse_calendar_date(date_to)
    if date_from and date_to and date_from > date_to:
        raise ValueError("Start date must not be after end date.")
    key = f"{prefix}followup"
    raw_statuses = args.getlist(key) if key in args else [default_followup]
    statuses = []
    for raw in raw_statuses:
        status = raw.strip()
        if status and status not in followup_values:
            raise ValueError("Invalid follow-up filter.")
        if status and status not in statuses:
            statuses.append(status)
    return priorities, date_from, date_to, statuses


def _parse_calendar_date(value: str) -> datetime.date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Date must be in YYYY-MM-DD format.")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Invalid calendar date.") from exc


def _adjacent_month(month: datetime.date, offset: int) -> str | None:
    month_index = (month.year - 1) * 12 + month.month - 1 + offset
    if not 0 <= month_index < 9999 * 12:
        return None
    year, month_number = divmod(month_index, 12)
    return f"{year + 1:04d}-{month_number + 1:02d}"


def _voicemail_date(record: TranscriptRecord) -> datetime.date | None:
    if record.voicemail_date:
        try:
            return datetime.datetime.strptime(record.voicemail_date, "%B %d, %Y").date()
        except ValueError:
            logging.warning("Invalid voicemail date in transcript %s", record.filename)
    return None


def _record_date(record: TranscriptRecord) -> datetime.date | None:
    voicemail_date = _voicemail_date(record)
    if voicemail_date:
        return voicemail_date
    for value in (record.received_date, record.email_date, record.source_created):
        try:
            return datetime.datetime.fromisoformat(value).date()
        except ValueError:
            continue
    return None


def _normalized_phone_text(*values: str) -> str:
    return re.sub(r"\D", "", " ".join(values))


def _filename_phone(value: str, gmail_message_id: str) -> str:
    filename = value.replace("\\", "/").rsplit("/", 1)[-1]
    if gmail_message_id:
        prefix = f"{gmail_message_id[:12]}-"
        if filename.startswith(prefix):
            filename = filename[len(prefix):]
    return _normalized_phone_text(filename)


def _caller_number(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"\+?[0-9\s().-]+", value):
        return ""
    number = _normalized_phone_text(value)
    return number if 7 <= len(number) <= 15 else ""


def _call_history_numbers(
    record: TranscriptRecord, business_lines: dict[str, str],
) -> list[tuple[str, str]]:
    if not business_lines:
        return []
    numbers: list[tuple[str, str]] = []
    for label, value in (("Caller ID", record.caller_id), ("Transcript phone", record.extracted_phone)):
        number = phone_number(value)
        if number and number not in business_lines.values() and all(
            number != existing for _, existing in numbers
        ):
            numbers.append((label, number))
    return numbers


def _call_history_number(record: TranscriptRecord, business_lines: dict[str, str]) -> str:
    numbers = _call_history_numbers(record, business_lines)
    return numbers[0][1] if numbers else ""


def _matching_numbers(caller_id: str, phone: str) -> frozenset[str]:
    return frozenset(
        number for number in (_caller_number(caller_id), _caller_number(phone)) if number
    )


def _connected_caller_numbers(db: sqlite3.Connection, callers: Iterable[str]) -> set[str]:
    connected = set(callers)
    if not connected:
        return connected
    neighbors: dict[str, set[str]] = {}
    for caller_id, phone in db.execute(
        "SELECT coalesce(json_extract(data, '$.caller_id'), ''), "
        "coalesce(json_extract(data, '$.extracted_phone'), '') FROM transcripts"
    ):
        numbers = _matching_numbers(caller_id, phone)
        for number in numbers:
            neighbors.setdefault(number, set()).update(numbers - {number})
    pending = list(connected)
    while pending:
        number = pending.pop()
        for neighbor in neighbors.get(number, set()) - connected:
            connected.add(neighbor)
            pending.append(neighbor)
    return connected


def _delete_token(app: Flask, record_id: str) -> str:
    return _action_token(app, record_id, "delete")


def _action_token(app: Flask, record_id: str, action: str) -> str:
    secret = app.config["DELETE_SECRET"]
    return hmac.new(
        secret,
        f"{action}:{record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()


def write_reprocess_request(directory: str, message_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
        raise ValueError("Invalid Gmail message ID")

    request_directory = Path(directory) / ".gmail-reprocess-requests"
    request_directory.mkdir(parents=True, exist_ok=True)
    request_path = request_directory / f"{uuid.uuid4().hex}.json"
    temporary_path = request_path.with_suffix(".tmp")
    temporary_path.write_text(
        json.dumps({"message_id": message_id}),
        encoding="utf-8",
    )
    temporary_path.replace(request_path)


def _safe_transcript_path(directory: str, transcript_path: str) -> Path:
    root = Path(directory).resolve()
    path = Path(transcript_path).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise WebAppError("Transcript path is outside the configured directory") from exc
    if path.suffix.lower() != ".txt":
        raise WebAppError("Only TXT transcript files can be deleted")
    return path


def _source_audio_path(directory: str, source_file: str) -> Path | None:
    if not source_file:
        return None
    try:
        Path(source_file).lstat()
    except FileNotFoundError:
        return None
    root = Path(directory).resolve()
    path = Path(source_file).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise WebAppError(
            "Source file is outside the configured transcript directory"
        ) from exc
    if path.is_symlink():
        raise WebAppError("Source file cannot be a symbolic link")
    if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise WebAppError("Source file is not a supported audio/video file")
    return path


def _recording_duration(path: Path) -> str:
    result = subprocess.run(
        [
            find_ffprobe(), "-v", "error", "-show_entries",
            "stream=codec_type,duration:stream_tags=DURATION:format=duration",
            "-of", "json", str(path),
        ],
        capture_output=True, check=True, timeout=30, **subprocess_hide_window_kwargs(),
    )
    seconds = audio_stream_duration(json.loads(result.stdout))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Recording duration is unavailable")
    hours, remainder = divmod(math.ceil(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _sort_records(
    records: list[TranscriptRecord],
    sort_order: str,
) -> list[TranscriptRecord]:
    if sort_order not in ("newest", "oldest"):
        sort_order = "newest"
    dated_records = sorted(
        records,
        key=_record_timestamp,
        reverse=sort_order == "newest",
    )
    return sorted(dated_records, key=lambda record: record.high_priority, reverse=True)


def _group_caller_records(
    records: list[TranscriptRecord], sort_order: str, all_dates: bool = False,
) -> list[list[TranscriptRecord]]:
    ordered = _sort_records(records, sort_order)
    parents = list(range(len(ordered)))
    by_number: dict[tuple[datetime.date | None, str], int] = {}

    def root(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, record in enumerate(ordered):
        date = None if all_dates else _record_date(record)
        if date is None and not all_dates:
            continue
        for number in record.matching_numbers:
            key = (date, number)
            if key in by_number:
                first, second = root(index), root(by_number[key])
                # The earliest sorted record determines the group's priority and position.
                parents[max(first, second)] = min(first, second)
            else:
                by_number[key] = index

    grouped: dict[int, list[TranscriptRecord]] = {}
    for index, record in enumerate(ordered):
        grouped.setdefault(root(index), []).append(record)
    groups = list(grouped.values())
    for group in groups:
        if len(group) > 1:
            group.sort(key=_record_timestamp, reverse=sort_order != "oldest")
    return groups


def _voicemail_received_window(
    record: TranscriptRecord,
) -> tuple[datetime.datetime, datetime.datetime] | None:
    if record.voicemail_time:
        voicemail_date = _voicemail_date(record)
        if voicemail_date is not None:
            try:
                voicemail_time = datetime.datetime.strptime(record.voicemail_time, "%I:%M %p").time()
            except ValueError:
                logging.warning("Invalid voicemail time in transcript %s", record.filename)
            else:
                start = datetime.datetime.combine(voicemail_date, voicemail_time)
                return start, start + datetime.timedelta(seconds=59)
    for value in (record.received_date, record.email_date):
        if not re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", value):
            continue
        try:
            received = datetime.datetime.fromisoformat(value).replace(tzinfo=None)
        except ValueError:
            logging.warning("Invalid received date in transcript %s", record.filename)
            continue
        if not re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", value):
            return received, received + datetime.timedelta(seconds=59)
        return received, received
    return None


def _called_patient_after(record: TranscriptRecord) -> datetime.datetime | None:
    window = _voicemail_received_window(record)
    return window[1] if window else None


def _calls_without_matching_voicemails(
    calls: list[dict[str, str]], records: list[TranscriptRecord],
) -> list[dict[str, str]]:
    incoming = [
        (index, phone_number(call["Caller"]), call_timestamp(call["Start time"]),
         call_timestamp(call["End time"]))
        for index, call in enumerate(calls)
        if call["Calling/Receiving"] == "Receiving"
    ]
    matches: list[list[int]] = []
    for record in records:
        caller = phone_number(record.caller_id)
        if not caller or not record.voicemail_date or not record.voicemail_time:
            continue
        try:
            minute = datetime.datetime.strptime(
                f"{record.voicemail_date} {record.voicemail_time}", "%B %d, %Y %I:%M %p"
            )
        except ValueError:
            logging.warning("Invalid voicemail date or time in transcript %s", record.filename)
            continue
        end_of_minute = minute + datetime.timedelta(seconds=59)
        matches.append([
            index for index, number, start, end in incoming
            if number == caller and start <= end and start <= end_of_minute and end >= minute
        ])
    counts = Counter(index for candidates in matches for index in candidates)
    suppressed = {
        candidates[0] for candidates in matches
        if len(candidates) == 1 and counts[candidates[0]] == 1
    }
    return [call for index, call in enumerate(calls) if index not in suppressed]


def _record_timestamp(record: TranscriptRecord) -> datetime.datetime:
    fallback = datetime.datetime.min
    for value in (record.received_date, record.email_date, record.source_created):
        if not value:
            continue
        try:
            fallback = datetime.datetime.fromisoformat(value).replace(tzinfo=None)
            break
        except ValueError:
            continue

    voicemail_date = _voicemail_date(record)
    if voicemail_date is None:
        return fallback
    voicemail_time = fallback.time()
    if record.voicemail_time:
        try:
            voicemail_time = datetime.datetime.strptime(
                record.voicemail_time, "%I:%M %p"
            ).time()
        except ValueError:
            logging.warning("Invalid voicemail time in transcript %s", record.filename)
    return datetime.datetime.combine(voicemail_date, voicemail_time)


def _record_to_dict(record: TranscriptRecord) -> dict[str, Any]:
    return {
        "id": record.record_id,
        "filename": record.filename,
        "source_file": record.source_file,
        "source_created": record.source_created,
        "source_modified": record.source_modified,
        "email_date": record.email_date,
        "received_date": record.received_date,
        "voicemail_date": record.voicemail_date,
        "voicemail_time": record.voicemail_time,
        "voicemail_priority": record.voicemail_priority,
        "followup_status": record.followup_status,
        "caller_id": record.caller_id,
        "gmail_message_id": record.gmail_message_id,
        "extracted_date": record.extracted_date,
        "extracted_time": record.extracted_time,
        "extracted_phone": record.extracted_phone,
        "transcript": record.transcript,
    }


def run_web_app(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="buzz web")
    parser.add_argument(
        "--directory",
        required=True,
        help="Directory containing generated TXT transcripts.",
    )
    parser.add_argument(
        "--source-directory",
        help=(
            "Trusted directory containing source audio/video files. "
            "Defaults to --directory."
        ),
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--title", help="Title shown on the login and transcript pages.")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--threads",
        type=int,
        default=4,
        help="Number of Waitress worker threads.",
    )
    args = parser.parse_args(argv)

    username = os.getenv("BUZZ_WEB_USERNAME", "")
    password = os.getenv("BUZZ_WEB_PASSWORD", "") or get_secret(
        "buzz.web.password"
    )
    try:
        app = create_app(
            args.directory,
            username,
            password,
            source_directory=args.source_directory,
            health_token=os.environ.get("BUZZ_WEB_HEALTH_TOKEN", ""),
            title=args.title,
            max_live_pages=max(0, min(3, args.threads - 1)),
        )
        try:
            if args.debug:
                app.run(host=args.host, port=args.port, debug=True)
            else:
                serve(
                    app,
                    host=args.host,
                    port=args.port,
                    threads=args.threads,
                    url_scheme="http",
                )
        finally:
            app.extensions["transcript_events"].close()
            app.extensions["transcript_index"].close()
    except (WebAppError, OSError) as exc:
        logging.exception("Transcript web server failed")
        print(f"Error: {exc}")
        return 1
    return 0
