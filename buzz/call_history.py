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
from dataclasses import dataclass
from pathlib import Path


FIELDS = (
    "Row", "Caller", "Receiving number", "Calling/Receiving", "Start time",
    "End time", "Call duration", "Call type", "Authorization code",
    "Long distance carrier", "Internal/External", "Group name", "Department",
    "Call transfer", "Call park", "Call pick-up", "Missed call", "Redirected Call",
)
BUSINESS_LINE_LABELS = ("Autoattendant", "Receptionist", "Fax")

_AUTOATTENDANT_LEGS_SQL = """
    SELECT coalesce(nullif(caller_number, ''), json_extract(data, '$."Caller"')) AS caller,
        substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE AS end_time,
        min(start_time) AS first_start
    FROM calls
    WHERE json_extract(data, '$."Calling/Receiving"') = 'Receiving'
        AND receiving_number = ? AND caller_number != receiving_number
    GROUP BY caller, end_time
    HAVING (? = '' OR first_start >= ?)
        AND (? = '' OR first_start >= ?)
        AND (? = '' OR first_start <= ?)
"""

_HISTORICAL_LEGS_SQL = """
    SELECT coalesce(nullif(caller_number, ''), json_extract(data, '$."Caller"')) AS caller,
        substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE AS end_time,
        min(start_time) AS first_start
    FROM calls
    WHERE json_extract(data, '$."Calling/Receiving"') = 'Receiving'
        AND receiving_number = ? AND caller_number != receiving_number
    GROUP BY caller, end_time
    HAVING first_start < ?
        AND (? = '' OR first_start >= ?)
        AND (? = '' OR first_start <= ?)
"""

_VOICEMAIL_LEGS_SQL = """
    SELECT min(start_time) AS first_start
    FROM calls
    WHERE json_extract(data, '$."Calling/Receiving"') = 'Calling'
        AND lower(trim(json_extract(data, '$."Receiving number"'))) = 'voicemail'
    GROUP BY coalesce(nullif(caller_number, ''), json_extract(data, '$."Caller"')),
        substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE
"""


@dataclass(frozen=True)
class InferredCall:
    legs: list[dict[str, str]]
    ambiguous: bool


@dataclass
class _CallGroup:
    start: str
    starts: set[str]
    end: str


@dataclass(frozen=True)
class VoicemailRouteMetrics:
    missed: int | None
    missed_by_day: dict[str, int] | None
    missed_historical: int | None
    missed_transferred: int | None
    autoattendant: int | None
    receptionist: int | None
    missed_to_voicemail: int | None
    transferred_to_voicemail: int | None
    unclassified: int


@dataclass(frozen=True)
class DailyCallMetrics:
    autoattendant: dict[str, int] | None
    historical: dict[str, int] | None
    voicemail: dict[str, int]


@dataclass(frozen=True)
class CallDistribution:
    counts: dict[str, int]
    unmatched_transfers: int
    unmatched_voicemails: int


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
            autoattendant, receptionist, activation_date = self._autoattendant_settings(db)
            rows = db.execute(
                "SELECT fingerprint, occurrence, data FROM calls "
                "WHERE (caller_number = ? OR receiving_number = ?) "
                "ORDER BY start_time, fingerprint, occurrence",
                (number, number),
            ).fetchall()
            if not autoattendant or not receptionist:
                return [json.loads(row[2]) for row in rows]
            candidates = db.execute(
                """SELECT fingerprint, occurrence, caller_number, receiving_number,
                          start_time, data
                   FROM calls
                   WHERE substr(json_extract(data, '$."End time"'), 1, 20)
                       COLLATE NOCASE IN (
                           SELECT substr(json_extract(data, '$."End time"'), 1, 20)
                           FROM calls
                           WHERE (caller_number = ? OR receiving_number = ?)
                               AND ((receiving_number = ? AND
                                     json_extract(data, '$."Calling/Receiving"') = 'Receiving')
                                   OR (caller_number = ? AND receiving_number = ? AND
                                       json_extract(data, '$."Calling/Receiving"') = 'Calling'))
                       )
                   ORDER BY start_time, fingerprint, occurrence""",
                (number, number, autoattendant, autoattendant, receptionist),
            ).fetchall()

        by_end: dict[str, list[tuple[str, int, str, str, str, dict[str, str]]]] = {}
        for fingerprint, occurrence, caller, receiving, start, encoded in candidates:
            data = json.loads(encoded)
            end = data["End time"][:20].casefold()
            by_end.setdefault(end, []).append(
                (fingerprint, occurrence, caller, receiving, start, data)
            )

        replaced: set[tuple[str, int]] = set()
        inferred = []
        for group in by_end.values():
            incoming = [
                row for row in group
                if row[3] == autoattendant and row[2] != autoattendant
                and row[5]["Calling/Receiving"] == "Receiving"
            ]
            callers = {row[2] or row[5]["Caller"] for row in incoming}
            transfers = [
                row for row in group
                if row[2] == autoattendant and row[3] == receptionist
                and row[5]["Calling/Receiving"] == "Calling"
            ]
            if len(callers) != 1 or len(transfers) != 1:
                continue
            root = incoming[0]
            transfer = transfers[0]
            caller = root[2]
            end = call_timestamp(root[5]["End time"]).isoformat(sep=" ")
            if (
                not caller or caller in (autoattendant, receptionist)
                or number not in (caller, receptionist, autoattendant)
                or (activation_date and root[4][:10] < activation_date)
                or not root[4] <= transfer[4] <= end
            ):
                continue
            replaced.update((row[0], row[1]) for row in incoming)
            if number != autoattendant:
                call = dict(root[5])
                call["Receiving number"] = transfer[5]["Receiving number"]
                call["_inferred_transfer"] = "1"
                inferred.append(call)
                replaced.add((transfer[0], transfer[1]))
            replaced.update(
                (row[0], row[1]) for row in group
                if row[2] == caller and row[3] == receptionist
                and row[5]["Calling/Receiving"] == "Receiving"
                and root[4] <= row[4] <= end
            )
        result = [json.loads(data) for fingerprint, occurrence, data in rows
                  if (fingerprint, occurrence) not in replaced]
        result.extend(inferred)
        return sorted(result, key=lambda call: call_timestamp(call["Start time"]))

    def summary(self) -> tuple[int, str, str, str]:
        with closing(self._connect()) as db:
            count, first, last = db.execute(
                "SELECT count(*), coalesce(min(start_time), ''), "
                "coalesce(max(start_time), '') FROM calls"
            ).fetchone()
            row = db.execute("SELECT value FROM settings WHERE key = 'last_import'").fetchone()
            return count, first, last, row[0] if row else ""

    def metrics(self) -> tuple[int, int]:
        with closing(self._connect()) as db:
            total, = db.execute("SELECT count(*) FROM calls").fetchone()
        return total, self.path.stat().st_size

    @staticmethod
    def _autoattendant_settings(db: sqlite3.Connection) -> tuple[str, str, str]:
        row = db.execute("SELECT value FROM settings WHERE key = 'business_lines'").fetchone()
        lines = json.loads(row[0]) if row else {}
        row = db.execute(
            "SELECT value FROM settings WHERE key = 'historical_business_line'"
        ).fetchone()
        activation_date = json.loads(row[0])["activation_date"] if row else ""
        return lines.get("Autoattendant", ""), lines.get("Receptionist", ""), activation_date

    def autoattendant_metrics(
        self, date_from: str = "", date_to: str = "",
    ) -> tuple[int, int] | None:
        with closing(self._connect()) as db:
            autoattendant, receptionist, activation_date = self._autoattendant_settings(db)
            if not autoattendant or not receptionist:
                return None
            only, transferred = db.execute(
                f"""WITH auto_legs AS ({_AUTOATTENDANT_LEGS_SQL}), auto_counts AS (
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
                (
                    autoattendant, activation_date, activation_date,
                    date_from, date_from, date_to, f"{date_to} 23:59:59",
                    autoattendant, receptionist,
                ),
            ).fetchone()
        return only, transferred

    def recent_autoattendant_calls(
        self, date_from: str, date_to: str,
    ) -> list[InferredCall] | None:
        with closing(self._connect()) as db:
            autoattendant, receptionist, activation_date = self._autoattendant_settings(db)
            if not autoattendant or not receptionist:
                return None
            roots = db.execute(
                f"""SELECT caller, end_time, first_start FROM ({_AUTOATTENDANT_LEGS_SQL})
                    ORDER BY first_start DESC, caller, end_time LIMIT 10""",
                (
                    autoattendant, activation_date, activation_date,
                    date_from, date_from, date_to, f"{date_to} 23:59:59",
                ),
            ).fetchall()
            if not roots:
                return []
            placeholders = ", ".join("?" for _ in roots)
            rows = db.execute(
                f"""SELECT caller_number, receiving_number, start_time, data
                    FROM calls
                    WHERE substr(json_extract(data, '$."End time"'), 1, 20)
                        COLLATE NOCASE IN ({placeholders})
                    ORDER BY start_time, fingerprint, occurrence""",
                [root[1] for root in roots],
            ).fetchall()

        by_end: dict[str, list[tuple[str, str, str, dict[str, str]]]] = {}
        for caller, receiving, start, encoded in rows:
            data = json.loads(encoded)
            end = data["End time"][:20].casefold()
            by_end.setdefault(end, []).append((caller, receiving, start, data))

        timelines = []
        for caller, end, first_start in roots:
            candidates = by_end[end.casefold()]
            incoming = [
                row for row in candidates
                if row[1] == autoattendant and row[0] != autoattendant
                and row[3]["Calling/Receiving"] == "Receiving"
            ]
            root = next(
                row for row in incoming
                if (row[0] or row[3]["Caller"]) == caller and row[2] == first_start
            )
            caller_keys = {row[0] or row[3]["Caller"] for row in incoming}
            end_time = call_timestamp(root[3]["End time"])

            def follows(row: tuple[str, str, str, dict[str, str]], start: str) -> bool:
                return start <= row[2] <= end_time.isoformat(sep=" ")

            transfers = [
                row for row in candidates
                if row[0] == autoattendant and row[1] == receptionist
                and row[3]["Calling/Receiving"] == "Calling" and follows(row, first_start)
            ]
            legs = [root[3]]
            ambiguous = bool(transfers) and (len(caller_keys) != 1 or len(transfers) != 1)
            if transfers and not ambiguous:
                legs.append(transfers[0][3])
            if not ambiguous:
                owner = receptionist if transfers else autoattendant
                last_start = transfers[0][2] if transfers else first_start
                voicemail = [
                    row for row in candidates
                    if row[0] == owner and row[3]["Calling/Receiving"] == "Calling"
                    and row[3]["Receiving number"].strip().casefold() == "voicemail"
                    and follows(row, last_start)
                ]
                if voicemail and (len(caller_keys) != 1 or len(voicemail) != 1):
                    ambiguous = True
                elif voicemail:
                    legs.append(voicemail[0][3])
            timelines.append(InferredCall(legs=legs, ambiguous=ambiguous))
        return timelines

    def historical_business_line(self) -> dict[str, str]:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'historical_business_line'"
            ).fetchone()
            return json.loads(row[0]) if row else {}

    def historical_incoming_calls(self, date_from: str = "", date_to: str = "") -> int | None:
        history = self.historical_business_line()
        if not history:
            return None
        with closing(self._connect()) as db:
            count, = db.execute(
                f"SELECT count(*) FROM ({_HISTORICAL_LEGS_SQL})",
                (
                    history["number"], history["activation_date"],
                    date_from, date_from, date_to, f"{date_to} 23:59:59",
                ),
            ).fetchone()
        return count

    def voicemail_call_metrics(
        self, before: str | None, date_from: str = "", date_to: str = "",
    ) -> tuple[int, int | None]:
        with closing(self._connect()) as db:
            total, historical = db.execute(
                f"""SELECT count(*), count(CASE WHEN first_start < ? THEN 1 END)
                   FROM ({_VOICEMAIL_LEGS_SQL})
                   WHERE (? = '' OR first_start >= ?)
                       AND (? = '' OR first_start <= ?)""",
                (before, date_from, date_from, date_to, f"{date_to} 23:59:59"),
            ).fetchone()
        return total, historical if before is not None else None

    def daily_call_metrics(self, date_from: str, date_to: str) -> DailyCallMetrics:
        with closing(self._connect()) as db:
            autoattendant, receptionist, activation_date = self._autoattendant_settings(db)
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'historical_business_line'"
            ).fetchone()
            history = json.loads(row[0]) if row else None
            bounds = (date_from, date_from, date_to, f"{date_to} 23:59:59")
            auto = None
            if autoattendant and receptionist:
                auto = dict(db.execute(
                    f"""SELECT substr(first_start, 1, 10), count(*)
                        FROM ({_AUTOATTENDANT_LEGS_SQL}) GROUP BY 1""",
                    (autoattendant, activation_date, activation_date, *bounds),
                ))
            historical = None
            if history:
                historical = dict(db.execute(
                    f"""SELECT substr(first_start, 1, 10), count(*)
                        FROM ({_HISTORICAL_LEGS_SQL}) GROUP BY 1""",
                    (history["number"], history["activation_date"], *bounds),
                ))
            voicemail = dict(db.execute(
                f"""SELECT substr(first_start, 1, 10), count(*)
                    FROM ({_VOICEMAIL_LEGS_SQL})
                    WHERE (? = '' OR first_start >= ?) AND (? = '' OR first_start <= ?)
                    GROUP BY 1""",
                bounds,
            ))
        return DailyCallMetrics(auto, historical, voicemail)

    def voicemail_route_metrics(self, date_from: str, date_to: str) -> VoicemailRouteMetrics:
        with closing(self._connect()) as db:
            autoattendant, receptionist, activation_date = self._autoattendant_settings(db)
            row = db.execute(
                "SELECT value FROM settings WHERE key = 'historical_business_line'"
            ).fetchone()
            historical = json.loads(row[0])["number"] if row else ""
            rows = db.execute(
                """SELECT caller_number, receiving_number, start_time, data FROM calls
                   WHERE json_extract(data, '$."Calling/Receiving"') = 'Receiving'
                       OR (json_extract(data, '$."Calling/Receiving"') = 'Calling'
                           AND (lower(trim(json_extract(data, '$."Receiving number"'))) = 'voicemail'
                                OR (caller_number = ? AND receiving_number = ?
                                    AND caller_number != '' AND receiving_number != '')))""",
                (autoattendant, receptionist),
            )
            incoming: dict[tuple[str, str, str], _CallGroup] = {}
            voicemail: dict[tuple[str, str, str], _CallGroup] = {}
            transfers: dict[tuple[str, str, str], set[str]] = {}
            historical_durations: dict[tuple[str, str, str], set[str]] = {}
            for caller, receiving, start, encoded in rows:
                data = json.loads(encoded)
                if data["Calling/Receiving"] == "Receiving" and caller and caller == receiving:
                    continue
                end = call_timestamp(data["End time"]).isoformat(sep=" ")
                caller = caller or data["Caller"]
                if data["Calling/Receiving"] == "Receiving" or (
                    receptionist and receiving == receptionist
                ):
                    key = (caller, receiving or data["Receiving number"], end)
                    groups = incoming
                    if data["Calling/Receiving"] == "Calling":
                        transfers.setdefault(key, set()).add(data["Call duration"])
                    elif historical and receiving == historical and caller != historical:
                        historical_durations.setdefault(key, set()).add(data["Call duration"])
                else:
                    key = (caller, "", end)
                    groups = voicemail
                group = groups.get(key)
                if group is None:
                    groups[key] = _CallGroup(start, {start}, end)
                else:
                    group.start = min(group.start, start)
                    group.starts.add(start)

        def in_range(start: str) -> bool:
            return (not date_from or start[:10] >= date_from) and (
                not date_to or start[:10] <= date_to
            )

        starts: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        ends: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        for key, group in incoming.items():
            for start in group.starts:
                starts.setdefault((key[1], start), set()).add(key)
            ends.setdefault((key[1], group.end), set()).add(key)

        transfer_roots: dict[tuple[str, str, str], set[tuple[str, str, str]]] = {}
        for key in transfers:
            transfer = incoming[key]
            transfer_roots[key] = {
                root for root in ends.get((autoattendant, transfer.end), set())
                if root[0] != autoattendant
                and incoming[root].start <= transfer.start <= incoming[root].end
                and (not activation_date or incoming[root].start[:10] >= activation_date)
            }
        root_counts = Counter(root for roots in transfer_roots.values() for root in roots)
        roots_by_transfer = {
            key: next(iter(roots)) for key, roots in transfer_roots.items()
            if len(roots) == 1 and root_counts[next(iter(roots))] == 1
        }

        candidates: dict[tuple[str, str, str], set[tuple[str, str, str]]] = {}
        owners: dict[tuple[tuple[str, str, str], tuple[str, str, str]], str] = {}
        for key, group in voicemail.items():
            caller = key[0]
            if not caller or caller not in (historical, receptionist, autoattendant):
                continue
            matches = set()
            for start in group.starts:
                matches.update(starts.get((caller, start), set()))
            matches.update(
                candidate for candidate in ends.get((caller, group.end), set())
                if incoming[candidate].start <= group.start <= incoming[candidate].end
            )
            for candidate in matches:
                before_activation = bool(
                    activation_date and incoming[candidate].start[:10] < activation_date
                )
                if caller == historical and candidate in historical_durations and before_activation:
                    owners[key, candidate] = "receptionist"
                elif caller == receptionist and receptionist:
                    owners[key, candidate] = "receptionist"
                elif caller == autoattendant and autoattendant and not before_activation:
                    owners[key, candidate] = "autoattendant"
            candidates[key] = {candidate for candidate in matches if (key, candidate) in owners}

        match_counts: Counter[tuple[str, str, str]] = Counter(
            candidate for matches in candidates.values() for candidate in matches
        )
        missed_transferred_roots = {
            roots_by_transfer[key] for key, durations in transfers.items()
            if key in roots_by_transfer
            and all(re.fullmatch(r"0+:00:00", duration) for duration in durations)
        }
        historical_roots = {
            key for key in historical_durations
            if incoming[key].start[:10] < activation_date
        }
        missed_historical_roots = {
            key for key in historical_roots
            if all(re.fullmatch(r"0+:00:00", duration) for duration in historical_durations[key])
        }
        transferred_voicemail_roots = set()
        auto_count = reception_count = missed_to_voicemail = unclassified = 0
        for key, group in voicemail.items():
            matches = candidates.get(key, set())
            if len(matches) != 1 or match_counts[next(iter(matches))] != 1:
                if in_range(group.start):
                    unclassified += 1
                continue
            match_key = next(iter(matches))
            root = roots_by_transfer.get(match_key)
            owner = owners[key, match_key]
            historical_match = match_key in historical_roots and owner == "receptionist"
            if historical_match:
                missed_historical_roots.add(match_key)
            if root is not None and owner == "receptionist":
                missed_transferred_roots.add(root)
                transferred_voicemail_roots.add(root)
            if not in_range(group.start):
                continue
            if owner == "autoattendant":
                auto_count += 1
            else:
                reception_count += 1
            missed_to_voicemail += int(historical_match or (root is not None and owner == "receptionist"))

        missed_roots = missed_historical_roots | missed_transferred_roots
        configured = bool(historical or (autoattendant and receptionist))
        missed_by_day = (
            Counter(incoming[root].start[:10] for root in missed_roots
                    if in_range(incoming[root].start))
            if configured else None
        )
        return VoicemailRouteMetrics(
            missed=sum(missed_by_day.values()) if missed_by_day is not None else None,
            missed_by_day=missed_by_day,
            missed_historical=(sum(in_range(incoming[root].start) for root in missed_historical_roots)
                               if historical else None),
            missed_transferred=(sum(in_range(incoming[root].start) for root in missed_transferred_roots)
                                if autoattendant and receptionist else None),
            autoattendant=auto_count if autoattendant else None,
            receptionist=reception_count if receptionist or historical else None,
            missed_to_voicemail=missed_to_voicemail if configured else None,
            transferred_to_voicemail=(
                sum(in_range(incoming[root].start) for root in transferred_voicemail_roots)
                if autoattendant and receptionist else None
            ),
            unclassified=unclassified,
        )

    def call_distribution(self, date_from: str, date_to: str) -> CallDistribution:
        distribution, _, _ = self._call_distribution_and_reception_contacts(date_from, date_to)
        return distribution

    def reception_contacts(self) -> dict[str, str]:
        _, outgoing, incoming = self._call_distribution_and_reception_contacts("", "")
        return {number: max(outgoing.get(number, ""), incoming.get(number, ""))
                for number in outgoing.keys() | incoming.keys()}

    @staticmethod
    def reception_incoming_contacts(db: sqlite3.Connection) -> dict[str, str]:
        _, incoming = CallHistory.reception_contact_maps(db)
        return incoming

    @staticmethod
    def reception_contact_maps(db: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
        settings = dict(db.execute(
            "SELECT key, value FROM call_history.settings "
            "WHERE key IN ('business_lines', 'historical_business_line')"
        ))
        lines = json.loads(settings.get("business_lines", "{}"))
        history = json.loads(settings.get("historical_business_line", "{}"))
        if not lines.get("Receptionist") and not history:
            return {}, {}
        rows = db.execute(
            "SELECT caller_number, receiving_number, start_time, data FROM call_history.calls"
        ).fetchall()
        _, outgoing, incoming = CallHistory._classify_calls(rows, lines, history, "", "")
        return outgoing, incoming

    def _call_distribution_and_reception_contacts(
        self, date_from: str, date_to: str,
    ) -> tuple[CallDistribution, dict[str, str], dict[str, str]]:
        with closing(self._connect()) as db:
            lines = self.business_lines()
            history = self.historical_business_line()
            rows = db.execute(
                "SELECT caller_number, receiving_number, start_time, data FROM calls"
            ).fetchall()
        return self._classify_calls(rows, lines, history, date_from, date_to)

    @staticmethod
    def _classify_calls(
        rows: list[tuple[str, str, str, str]], lines: dict[str, str],
        history: dict[str, str], date_from: str, date_to: str,
    ) -> tuple[CallDistribution, dict[str, str], dict[str, str]]:
        autoattendant = lines.get("Autoattendant", "")
        receptionist = lines.get("Receptionist", "")
        activation_date = history.get("activation_date", "")
        incoming: dict[tuple[str, str, str], _CallGroup] = {}
        outgoing: dict[tuple[str, str, str], _CallGroup] = {}
        voicemail: dict[tuple[str, str, str], _CallGroup] = {}
        durations: dict[tuple[str, str, str], set[str]] = {}
        incoming_durations: dict[tuple[str, str, str], set[str]] = {}
        for caller, receiving, start, encoded in rows:
            data = json.loads(encoded)
            caller = caller or data["Caller"].strip().casefold()
            receiving = receiving or data["Receiving number"].strip().casefold()
            if caller and caller == receiving:
                continue
            end = call_timestamp(data["End time"]).isoformat(sep=" ")
            key = (caller, receiving, end)
            if data["Calling/Receiving"] == "Receiving":
                groups = incoming
                incoming_durations.setdefault(key, set()).add(data["Call duration"])
            elif receiving == "voicemail":
                groups = voicemail
            else:
                groups = outgoing
                durations.setdefault(key, set()).add(data["Call duration"])
            group = groups.get(key)
            if group is None:
                groups[key] = _CallGroup(start, {start}, end)
            else:
                group.start = min(group.start, start)
                group.starts.add(start)

        def in_range(start: str) -> bool:
            return (not date_from or start[:10] >= date_from) and (
                not date_to or start[:10] <= date_to
            )

        auto_roots = {
            key for key, group in incoming.items()
            if autoattendant and key[1] == autoattendant
            and (not activation_date or group.start[:10] >= activation_date)
        }
        transfers = {
            key for key, group in outgoing.items()
            if autoattendant and receptionist and key[:2] == (autoattendant, receptionist)
            and (not activation_date or group.start[:10] >= activation_date)
        }
        roots_by_end: dict[str, set[tuple[str, str, str]]] = {}
        roots_by_caller_end: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        for root in auto_roots:
            roots_by_end.setdefault(root[2], set()).add(root)
            roots_by_caller_end.setdefault((root[0], root[2]), set()).add(root)
        transfer_candidates = {
            transfer: {
                root for root in roots_by_end.get(transfer[2], set())
                if incoming[root].start <= outgoing[transfer].start <= incoming[root].end
            }
            for transfer in transfers
        }
        root_candidates: dict[tuple[str, str, str], set[tuple[str, str, str]]] = {
            root: set() for root in auto_roots
        }
        for transfer, roots in transfer_candidates.items():
            for root in roots:
                root_candidates[root].add(transfer)
        linked_transfers = {
            transfer: next(iter(roots))
            for transfer, roots in transfer_candidates.items()
            if len(roots) == 1 and len(root_candidates[next(iter(roots))]) == 1
        }
        linked_roots = {root: transfer for transfer, root in linked_transfers.items()}

        # A receiving leg for a transferred call is not a second incoming call.
        duplicate_incoming = set(incoming) & set(outgoing)
        if receptionist:
            for key, group in incoming.items():
                if key[1] != receptionist:
                    continue
                if any(
                    root[0] == key[0] and root[2] == key[2]
                    and incoming[root].start <= group.start <= incoming[root].end
                    and root_candidates[root]
                    for root in roots_by_caller_end.get((key[0], key[2]), set())
                ):
                    duplicate_incoming.add(key)

        receptionist_roots = {
            key for key, group in incoming.items()
            if key not in auto_roots and key not in duplicate_incoming and (
                (history and key[1] == history["number"]
                 and group.start[:10] < activation_date)
                or (receptionist and key[1] == receptionist)
            )
        }
        targets = {root: (root, incoming[root]) for root in auto_roots}
        targets.update({root: (root, incoming[root]) for root in receptionist_roots})
        targets.update({
            transfer: (root, outgoing[transfer])
            for transfer, root in linked_transfers.items()
        })
        target_starts: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        target_ends: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        for target, (_, group) in targets.items():
            for start in group.starts:
                target_starts.setdefault((target[1], start), set()).add(target)
            target_ends.setdefault((target[1], group.end), set()).add(target)
        voicemail_candidates = {}
        for key, group in voicemail.items():
            matches = set()
            for start in group.starts:
                matches.update(target_starts.get((key[0], start), set()))
            matches.update(
                target for target in target_ends.get((key[0], group.end), set())
                if targets[target][1].start <= group.start <= targets[target][1].end
            )
            voicemail_candidates[key] = matches
        target_counts = Counter(
            target for matches in voicemail_candidates.values() for target in matches
        )
        voicemail_by_root: dict[
            tuple[str, str, str], list[tuple[tuple[str, str, str], tuple[str, str, str]]]
        ] = {}
        uncertain_voicemail_roots = set()
        unmatched_voicemails = 0
        for key, matches in voicemail_candidates.items():
            if len(matches) == 1 and target_counts[next(iter(matches))] == 1:
                target = next(iter(matches))
                voicemail_by_root.setdefault(targets[target][0], []).append((key, target))
            else:
                uncertain_voicemail_roots.update(targets[target][0] for target in matches)
                unmatched_voicemails += int(in_range(voicemail[key].start))
        matched_voicemail = {}
        for root, matches in voicemail_by_root.items():
            if len(matches) == 1:
                matched_voicemail[root] = matches[0][1]
            else:
                uncertain_voicemail_roots.add(root)
                unmatched_voicemails += sum(in_range(voicemail[key].start) for key, _ in matches)

        def receptionist_outcome(
            root: tuple[str, str, str], target: tuple[str, str, str], values: set[str]
        ) -> str:
            if root in uncertain_voicemail_roots:
                return "Receptionist · outcome unknown"
            if matched_voicemail.get(root) == target:
                return "Receptionist → voicemail"
            if len(values) != 1:
                return "Receptionist · outcome unknown"
            duration = next(iter(values))
            if not re.fullmatch(r"\d+:[0-5]\d:[0-5]\d", duration):
                return "Receptionist · outcome unknown"
            if not any(char in "123456789" for char in duration):
                return "Receptionist · missed without matched voicemail"
            return "Receptionist Answered call (Positive duration)"

        counts = {
            "Outgoing · receptionist": 0,
            "Outgoing · fax line": 0,
            "Outgoing · other or unconfigured": 0,
            "Autoattendant only": 0,
            "Autoattendant → voicemail": 0,
            "Receptionist Answered call (Positive duration)": 0,
            "Receptionist · missed without matched voicemail": 0,
            "Receptionist → voicemail": 0,
            "Receptionist · outcome unknown": 0,
            "Incoming · route unknown": 0,
            "Incoming · fax line": 0,
            "Incoming · other or unconfigured": 0,
        }
        outgoing_contacts: dict[str, str] = {}
        incoming_contacts: dict[str, str] = {}
        business_numbers = set(lines.values())
        if history:
            business_numbers.add(history["number"])

        def remember_contact(contacts: dict[str, str], number: str, start: str) -> None:
            number = phone_number(number)
            if number and number not in business_numbers:
                contacts[number] = max(contacts.get(number, ""), start)

        for key, group in outgoing.items():
            if key in transfers or not in_range(group.start):
                continue
            if (history and key[0] == history["number"]
                    and group.start[:10] < activation_date) or (
                receptionist and key[0] == receptionist
            ):
                label = "Outgoing · receptionist"
            elif lines.get("Fax") and key[0] == lines["Fax"]:
                label = "Outgoing · fax line"
            else:
                label = "Outgoing · other or unconfigured"
            counts[label] += 1
            values = durations[key]
            if label == "Outgoing · receptionist" and len(values) == 1:
                duration = next(iter(values))
                if re.fullmatch(r"\d+:[0-5]\d:[0-5]\d", duration) and any(
                    char in "123456789" for char in duration
                ):
                    remember_contact(outgoing_contacts, key[1], group.start)
        for root, group in incoming.items():
            if root in duplicate_incoming or not in_range(group.start):
                continue
            if root in auto_roots:
                transfer = linked_roots.get(root)
                vm_target = matched_voicemail.get(root)
                if (root_candidates[root] and transfer is None) or (
                    transfer is not None and vm_target == root
                ):
                    label = "Incoming · route unknown"
                elif transfer is None:
                    if root in uncertain_voicemail_roots or not receptionist:
                        label = "Incoming · route unknown"
                    else:
                        label = "Autoattendant → voicemail" if vm_target else "Autoattendant only"
                else:
                    label = receptionist_outcome(root, transfer, durations[transfer])
            elif root in receptionist_roots:
                label = receptionist_outcome(root, root, incoming_durations[root])
            elif lines.get("Fax") and root[1] == lines["Fax"]:
                label = "Incoming · fax line"
            else:
                label = "Incoming · other or unconfigured"
            counts[label] += 1
            if label == "Receptionist Answered call (Positive duration)":
                remember_contact(incoming_contacts, root[0], group.start)
        return CallDistribution(
            counts=counts,
            unmatched_transfers=sum(
                in_range(outgoing[key].start) for key in transfers if key not in linked_transfers
            ),
            unmatched_voicemails=unmatched_voicemails,
        ), outgoing_contacts, incoming_contacts

    def fax_metrics(self, date_from: str = "", date_to: str = "") -> tuple[int, int] | None:
        fax = self.business_lines().get("Fax")
        if not fax:
            return None
        with closing(self._connect()) as db:
            incoming, outgoing = db.execute(
                """SELECT count(CASE WHEN direction = 'Receiving' THEN 1 END),
                       count(CASE WHEN direction = 'Calling' THEN 1 END)
                   FROM (
                       SELECT
                           json_extract(data, '$."Calling/Receiving"') AS direction,
                           CASE WHEN receiving_number = ?
                               THEN coalesce(nullif(caller_number, ''),
                                             json_extract(data, '$."Caller"'))
                               ELSE coalesce(nullif(receiving_number, ''),
                                             json_extract(data, '$."Receiving number"'))
                           END AS counterpart,
                           substr(json_extract(data, '$."End time"'), 1, 20) COLLATE NOCASE
                               AS end_time,
                           min(start_time) AS first_start
                       FROM calls
                       WHERE caller_number != receiving_number AND (
                           (receiving_number = ? AND
                            json_extract(data, '$."Calling/Receiving"') = 'Receiving')
                           OR (caller_number = ? AND
                               json_extract(data, '$."Calling/Receiving"') = 'Calling')
                       )
                       GROUP BY direction, counterpart, end_time
                       HAVING (? = '' OR first_start >= ?)
                           AND (? = '' OR first_start <= ?)
                   )""",
                (fax, fax, fax, date_from, date_from, date_to, f"{date_to} 23:59:59"),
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
