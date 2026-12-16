import argparse
import calendar
import datetime
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flask import (
    Flask, Response, abort, jsonify, redirect, render_template, request, send_file,
    url_for,
)
from waitress import serve

from buzz.gmail import GmailError, create_gmail_service, get_message_attachment
from buzz.headless import current_memory_usage
from buzz.store.keyring_store import get_secret
from buzz.transcriber.transcriber import SUPPORTED_EXTENSIONS


class WebAppError(RuntimeError):
    pass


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
    for path in sorted(root.rglob("*.txt")):
        try:
            records.append(parse_transcript(path))
        except OSError as exc:
            raise WebAppError(f"Could not read transcript '{path}': {exc}") from exc
    return records


def parse_transcript(path: Path) -> TranscriptRecord:
    content = path.read_text(encoding="utf-8")
    metadata = {}
    transcript = content

    if "\n\nTranscript:\n" in content:
        metadata_text, transcript = content.split("\n\nTranscript:\n", 1)
        for line in metadata_text.splitlines():
            key, separator, value = line.partition(":")
            if separator:
                metadata[key.strip()] = value.strip()

    record_id = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return TranscriptRecord(
        record_id=record_id,
        path=str(path),
        filename=path.name,
        source_file=metadata.get("Source file", ""),
        source_created=metadata.get("Source created", ""),
        source_modified=metadata.get("Source modified", ""),
        email_date=metadata.get("Email date", ""),
        gmail_message_id=metadata.get("Gmail message ID", ""),
        extracted_date=metadata.get("Extracted date", ""),
        extracted_time=metadata.get("Extracted time", ""),
        extracted_phone=metadata.get("Extracted phone", ""),
        transcript=transcript.strip(),
    )


def create_app(
    transcript_directory: str,
    username: str,
    password: str,
    source_directory: str | None = None,
) -> Flask:
    if not username or not password:
        raise WebAppError(
            "Set BUZZ_WEB_USERNAME and BUZZ_WEB_PASSWORD before starting the web app"
        )

    app = Flask(__name__, template_folder="templates")
    app.config["TRANSCRIPT_DIRECTORY"] = transcript_directory
    app.config["SOURCE_DIRECTORY"] = source_directory or transcript_directory
    app.config["DELETE_SECRET"] = secrets.token_bytes(32)

    @app.before_request
    def require_login() -> Response | None:
        authorization = request.authorization
        if (
            authorization
            and hmac.compare_digest(authorization.username or "", username)
            and hmac.compare_digest(authorization.password or "", password)
        ):
            return None
        response = Response("Authentication required", 401)
        response.headers["WWW-Authenticate"] = 'Basic realm="Buzz transcripts"'
        return response

    @app.get("/")
    def index():
        records = load_transcripts(transcript_directory)
        query = request.args.get("q", "").strip().lower()
        date = request.args.get("date", "").strip() or datetime.date.today().isoformat()
        phone = request.args.get("phone", "").strip()
        sort_order = request.args.get("sort", "newest").strip().lower()
        try:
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

        matching = _filter_records(records, query, "", phone)
        date_counts: dict[datetime.date | None, int] = {}
        for record in matching:
            record_date = _record_date(record)
            date_counts[record_date] = date_counts.get(record_date, 0) + 1
        filtered = _sort_records(
            [record for record in matching if _record_date(record) == selected_date],
            sort_order,
        )
        weeks = [
            [
                datetime.date(month_date.year, month_date.month, day) if day else None
                for day in week
            ]
            for week in calendar.Calendar(firstweekday=6).monthdayscalendar(
                month_date.year, month_date.month
            )
        ]
        return render_template(
            "transcripts.html",
            records=filtered,
            query=query,
            date=date,
            month=month,
            month_date=month_date,
            weeks=weeks,
            date_counts=date_counts,
            previous_month=_adjacent_month(month_date, -1),
            next_month=_adjacent_month(month_date, 1),
            phone=phone,
            sort_order=sort_order,
            total=len(records),
            reprocess_token=_action_token(app, "global", "reprocess"),
        )

    @app.get("/transcript/<record_id>")
    def transcript_detail(record_id: str):
        records = load_transcripts(transcript_directory)
        record = next(
            (item for item in records if item.record_id == record_id), None
        )
        if record is None:
            abort(404)
        return render_template(
            "transcript_detail.html",
            record=record,
            delete_token=_delete_token(app, record.record_id),
            reprocess_token=_action_token(
                app, record.record_id, "reprocess"
            ),
            gmail_message_id=record.gmail_message_id,
            calendar_args=_calendar_query_args(),
        )

    @app.get("/transcript/<record_id>/attachment")
    def transcript_attachment(record_id: str):
        records = load_transcripts(transcript_directory)
        record = next(
            (item for item in records if item.record_id == record_id), None
        )
        if record is None or not record.gmail_attachment_filename:
            abort(404, description="Original Gmail attachment is unavailable.")

        filename = record.gmail_attachment_filename
        try:
            service = create_gmail_service(allow_interactive=False)
            data = get_message_attachment(service, record.gmail_message_id, filename)
        except GmailError:
            app.logger.exception("Could not retrieve the original Gmail attachment")
            abort(502, description="Could not retrieve the original Gmail attachment. "
                  "Check Gmail authorization and server logs.")
        if data is None:
            abort(404, description="Original Gmail attachment was not found.")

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

    @app.post("/transcript/<record_id>/delete")
    def delete_transcript(record_id: str):
        records = load_transcripts(transcript_directory)
        record = next(
            (item for item in records if item.record_id == record_id), None
        )
        if record is None:
            abort(404)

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
        records = load_transcripts(transcript_directory)
        record = next(
            (item for item in records if item.record_id == record_id), None
        )
        if record is None:
            abort(404)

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
        records = load_transcripts(transcript_directory)
        query = request.args.get("q", "").strip().lower()
        date = request.args.get("date", "").strip()
        phone = request.args.get("phone", "").strip()
        sort_order = request.args.get("sort", "newest").strip().lower()
        filtered = _filter_records(records, query, date, phone)
        filtered = _sort_records(filtered, sort_order)
        return jsonify([_record_to_dict(record) for record in filtered])

    @app.get("/health")
    def health():
        memory = current_memory_usage()
        return jsonify(
            {
                "status": "ok",
                "transcript_directory": transcript_directory,
                "transcript_count": len(load_transcripts(transcript_directory)),
                "memory": memory,
            }
        )

    return app


def _calendar_query_args() -> dict[str, str]:
    return {
        key: request.args[key]
        for key in ("date", "month", "q", "phone", "sort")
        if key in request.args
    }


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


def _record_date(record: TranscriptRecord) -> datetime.date | None:
    for value in (record.email_date, record.source_created):
        try:
            return datetime.datetime.fromisoformat(value).date()
        except ValueError:
            continue
    return None


def _filter_records(
    records: list[TranscriptRecord],
    query: str,
    date: str,
    phone: str,
) -> list[TranscriptRecord]:
    filtered = records
    if query:
        filtered = [
            record for record in filtered if query in record.searchable_text()
        ]
    if date:
        filtered = [
            record
            for record in filtered
            if date in record.email_date or date in record.source_created
        ]
    if phone:
        normalized_phone = re.sub(r"\D", "", phone)
        filtered = [
            record
            for record in filtered
            if normalized_phone
            and _phone_matches_fields(
                normalized_phone,
                record.filename,
                record.source_file,
                record.extracted_phone,
                record.transcript,
            )
        ]
    return filtered


def _normalized_phone_text(*values: str) -> str:
    return re.sub(r"\D", "", " ".join(values))


def _phone_matches_fields(normalized_phone: str, *values: str) -> bool:
    return any(
        normalized_phone in re.sub(r"\D", "", value)
        for value in values
    )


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


def _sort_records(
    records: list[TranscriptRecord],
    sort_order: str,
) -> list[TranscriptRecord]:
    if sort_order not in ("newest", "oldest"):
        sort_order = "newest"
    return sorted(
        records,
        key=_record_timestamp,
        reverse=sort_order == "newest",
    )


def _record_timestamp(record: TranscriptRecord) -> datetime.datetime:
    for value in (record.email_date, record.source_created):
        if not value:
            continue
        try:
            parsed = datetime.datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            return parsed
        except ValueError:
            continue
    return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


def _record_to_dict(record: TranscriptRecord) -> dict[str, Any]:
    return {
        "id": record.record_id,
        "filename": record.filename,
        "source_file": record.source_file,
        "source_created": record.source_created,
        "source_modified": record.source_modified,
        "email_date": record.email_date,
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
        )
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
    except (WebAppError, OSError) as exc:
        logging.exception("Transcript web server failed")
        print(f"Error: {exc}")
        return 1
    return 0
