import csv
import datetime
import hashlib
import io
import json
import os
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path


FIELDS = (
    "Row", "Caller", "Receiving number", "Calling/Receiving", "Start time",
    "End time", "Call duration", "Call type", "Authorization code",
    "Long distance carrier", "Internal/External", "Group name", "Department",
    "Call transfer", "Call park", "Call pick-up", "Missed call", "Redirected Call",
)
BUSINESS_LINE_LABELS = ("Autoattendant", "Receptionist", "Fax")


def phone_number(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"\+?[0-9\s().-]+", value):
        return ""
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if 7 <= len(digits) <= 15 else ""


def call_timestamp(value: str) -> datetime.datetime:
    match = re.fullmatch(r"(\d{4}-[A-Za-z]{3}-\d{2} \d{2}:\d{2}:\d{2}) \S+", value)
    if not match:
        raise ValueError("Invalid call timestamp.")
    try:
        return datetime.datetime.strptime(match.group(1), "%Y-%b-%d %H:%M:%S")
    except ValueError as exc:
        raise ValueError("Invalid call timestamp.") from exc


class CallHistory:
    def __init__(self, directory: str) -> None:
        self.path = Path(directory) / ".buzz-call-history.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA secure_delete = ON")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS calls (
                    fingerprint TEXT NOT NULL, occurrence INTEGER NOT NULL,
                    caller_number TEXT NOT NULL, receiving_number TEXT NOT NULL,
                    start_time TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY (fingerprint, occurrence)
                );
                CREATE INDEX IF NOT EXISTS calls_caller ON calls(caller_number);
                CREATE INDEX IF NOT EXISTS calls_receiving ON calls(receiving_number);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                """
            )
        except sqlite3.Error:
            db.close()
            raise
        return db

    def import_csv(self, content: bytes) -> tuple[int, int]:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("The CSV must be UTF-8 encoded.") from exc
        try:
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            if reader.fieldnames is None or len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValueError("Invalid CSV header.")
            if not set(FIELDS).issubset(reader.fieldnames):
                raise ValueError("This is not a Bell Detailed Call Reporting CSV.")
            occurrences: Counter[str] = Counter()
            added = total = 0
            with closing(self._connect()) as db, db:
                for row in reader:
                    total += 1
                    if None in row or any(row[field] is None for field in FIELDS):
                        raise ValueError(f"CSV row {reader.line_num} has the wrong number of columns.")
                    data = {field: row[field].strip() for field in FIELDS if field != "Row"}
                    try:
                        start = call_timestamp(data["Start time"])
                        call_timestamp(data["End time"])
                    except ValueError as exc:
                        raise ValueError(f"CSV row {reader.line_num}: {exc}") from exc
                    if data["Calling/Receiving"] not in ("Calling", "Receiving"):
                        raise ValueError(f"CSV row {reader.line_num} has an invalid call direction.")
                    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True)
                    fingerprint = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                    occurrences[fingerprint] += 1
                    cursor = db.execute(
                        "INSERT OR IGNORE INTO calls VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            fingerprint, occurrences[fingerprint],
                            phone_number(data["Caller"]), phone_number(data["Receiving number"]),
                            start.isoformat(sep=" "), encoded,
                        ),
                    )
                    added += cursor.rowcount
                if not total:
                    raise ValueError("The CSV contains no call records.")
                db.execute(
                    "INSERT INTO settings VALUES ('last_import', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (datetime.datetime.now().astimezone().isoformat(timespec="seconds"),),
                )
            return added, total
        except csv.Error as exc:
            raise ValueError(f"Invalid CSV: {exc}") from exc

    def search(self, number: str) -> list[dict[str, str]]:
        number = phone_number(number)
        if not number:
            raise ValueError("Enter a valid phone number.")
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'business_lines'"
            ).fetchone()
            autoattendant = json.loads(row[0]).get("Autoattendant", "") if row else ""
            rows = db.execute(
                "SELECT data FROM calls WHERE (caller_number = ? OR receiving_number = ?) "
                "AND (? = '' OR receiving_number != ?) "
                "ORDER BY start_time, fingerprint, occurrence",
                (number, number, autoattendant, autoattendant),
            )
            return [json.loads(row[0]) for row in rows]

    def summary(self) -> tuple[int, str, str, str]:
        with closing(self._connect()) as db:
            count, first, last = db.execute(
                "SELECT count(*), coalesce(min(start_time), ''), "
                "coalesce(max(start_time), '') FROM calls"
            ).fetchone()
            row = db.execute("SELECT value FROM settings WHERE key = 'last_import'").fetchone()
            return count, first, last, row[0] if row else ""

    def metrics(self) -> tuple[int, int, int, int]:
        with closing(self._connect()) as db:
            total, incoming, outgoing = db.execute(
                """SELECT count(*),
                   count(CASE WHEN json_extract(data, '$."Calling/Receiving"') = 'Receiving'
                              THEN 1 END),
                   count(CASE WHEN json_extract(data, '$."Calling/Receiving"') = 'Calling'
                              THEN 1 END)
                   FROM calls"""
            ).fetchone()
        return total, incoming, outgoing, self.path.stat().st_size

    def autoattendant_metrics(self) -> tuple[int, int] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'business_lines'"
            ).fetchone()
            lines = json.loads(row[0]) if row else {}
            autoattendant = lines.get("Autoattendant")
            receptionist = lines.get("Receptionist")
            if not autoattendant or not receptionist:
                return None
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'historical_business_line'"
            ).fetchone()
            activation_date = json.loads(row[0])["activation_date"] if row else ""
            only, transferred = db.execute(
                """WITH auto_legs AS (
                       SELECT DISTINCT
                           coalesce(nullif(caller_number, ''), json_extract(data, '$."Caller"'))
                               AS caller,
                           substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE
                               AS end_time
                       FROM calls
                       WHERE json_extract(data, '$."Calling/Receiving"') = 'Receiving'
                           AND receiving_number = ?
                           AND caller_number != receiving_number
                           AND (? = '' OR start_time >= ?)
                   ), auto_counts AS (
                       SELECT end_time, count(*) AS auto_calls
                       FROM auto_legs GROUP BY end_time
                   ), reception_counts AS (
                       SELECT substr(json_extract(data, '$."End time"'), 1, 20)
                           COLLATE NOCASE AS end_time, count(*) AS reception_calls
                       FROM calls
                       WHERE json_extract(data, '$."Calling/Receiving"') = 'Calling'
                           AND caller_number = ? AND receiving_number = ?
                       GROUP BY end_time
                   )
                   SELECT coalesce(sum(max(auto_calls - coalesce(reception_calls, 0), 0)), 0),
                       coalesce(sum(min(auto_calls, coalesce(reception_calls, 0))), 0)
                   FROM auto_counts LEFT JOIN reception_counts USING (end_time)""",
                (autoattendant, activation_date, activation_date, autoattendant, receptionist),
            ).fetchone()
        return only, transferred

    def historical_business_line(self) -> dict[str, str]:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'historical_business_line'"
            ).fetchone()
            return json.loads(row[0]) if row else {}

    def historical_incoming_calls(self) -> int | None:
        history = self.historical_business_line()
        if not history:
            return None
        with closing(self._connect()) as db:
            count, = db.execute(
                """SELECT count(*) FROM (
                       SELECT DISTINCT
                           coalesce(nullif(caller_number, ''), json_extract(data, '$."Caller"')),
                           substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE
                       FROM calls
                       WHERE json_extract(data, '$."Calling/Receiving"') = 'Receiving'
                           AND receiving_number = ? AND caller_number != receiving_number
                           AND start_time < ?
                   )""",
                (history["number"], history["activation_date"]),
            ).fetchone()
        return count

    def voicemail_call_metrics(self, before: str | None) -> tuple[int, int | None]:
        with closing(self._connect()) as db:
            total, historical = db.execute(
                """SELECT count(*), count(CASE WHEN first_start < ? THEN 1 END)
                   FROM (
                       SELECT min(start_time) AS first_start
                       FROM calls
                       WHERE json_extract(data, '$."Calling/Receiving"') = 'Calling'
                           AND lower(trim(json_extract(data, '$."Receiving number"'))) = 'voicemail'
                       GROUP BY
                           coalesce(nullif(caller_number, ''), json_extract(data, '$."Caller"')),
                           substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE
                   )""",
                (before,),
            ).fetchone()
        return total, historical if before is not None else None

    def fax_metrics(self) -> tuple[int, int] | None:
        fax = self.business_lines().get("Fax")
        if not fax:
            return None
        with closing(self._connect()) as db:
            incoming, outgoing = db.execute(
                """SELECT count(CASE WHEN direction = 'Receiving' THEN 1 END),
                       count(CASE WHEN direction = 'Calling' THEN 1 END)
                   FROM (
                       SELECT DISTINCT
                           json_extract(data, '$."Calling/Receiving"') AS direction,
                           CASE WHEN receiving_number = ?
                               THEN coalesce(nullif(caller_number, ''),
                                             json_extract(data, '$."Caller"'))
                               ELSE coalesce(nullif(receiving_number, ''),
                                             json_extract(data, '$."Receiving number"'))
                           END AS counterpart,
                           substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE
                               AS end_time
                       FROM calls
                       WHERE caller_number != receiving_number AND (
                           (receiving_number = ? AND
                            json_extract(data, '$."Calling/Receiving"') = 'Receiving')
                           OR (caller_number = ? AND
                               json_extract(data, '$."Calling/Receiving"') = 'Calling')
                       )
                   )""",
                (fax, fax, fax),
            ).fetchone()
        return incoming, outgoing

    def business_lines(self) -> dict[str, str]:
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'business_lines'").fetchone()
            return json.loads(row[0]) if row else {}

    def save_business_lines(
        self, lines: dict[str, str], history: dict[str, str] | None = None,
    ) -> None:
        normalized = {}
        for label in BUSINESS_LINE_LABELS:
            value = lines.get(label, "").strip()
            number = phone_number(value)
            if value and not number:
                raise ValueError(f"Invalid {label.lower()} number.")
            if number:
                normalized[label] = number
        if not normalized:
            raise ValueError("Enter at least one business line.")
        if len(set(normalized.values())) != len(normalized):
            raise ValueError("Business line numbers must be distinct.")
        if history is not None:
            value = history.get("number", "").strip()
            date = history.get("activation_date", "").strip()
            number = phone_number(value)
            if bool(value) != bool(date):
                raise ValueError("Enter both the previous receptionist number and activation date.")
            if value and not number:
                raise ValueError("Invalid previous receptionist number.")
            if date:
                try:
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                        raise ValueError
                    datetime.date.fromisoformat(date)
                except ValueError as exc:
                    raise ValueError("Invalid autoattendant activation date.") from exc
            history = {"number": number, "activation_date": date} if date else {}
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO settings VALUES ('business_lines', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(normalized),),
            )
            if history is not None:
                if history:
                    db.execute(
                        "INSERT INTO settings VALUES ('historical_business_line', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (json.dumps(history),),
                    )
                else:
                    db.execute("DELETE FROM settings WHERE key = 'historical_business_line'")
