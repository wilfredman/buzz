import base64
import datetime
import logging
import os
import re
import tempfile
import json
from dataclasses import dataclass
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google.oauth2 import service_account
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from buzz.store.keyring_store import get_secret, set_secret
from buzz.transcriber.transcriber import SUPPORTED_EXTENSIONS


GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_CREDENTIALS_SECRET = "gmail.oauth.credentials"
GMAIL_TOKEN_SECRET = "gmail.oauth.token"
PUBSUB_SERVICE_ACCOUNT_SECRET = "gmail.pubsub.service_account"


class GmailError(RuntimeError):
    pass


class GmailHistoryExpired(GmailError):
    pass


@dataclass
class GmailAttachment:
    path: str
    email_datetime: datetime.datetime
    message_id: str
    filename: str
    received_datetime: datetime.datetime | None = None
    voicemail_date: str | None = None
    voicemail_time: str | None = None


def _load_or_migrate_secret(
    secret_name: str,
    file_path: str | None,
) -> str:
    secret = get_secret(secret_name)
    if secret:
        return secret
    if not file_path or not os.path.exists(file_path):
        return ""
    with open(file_path, encoding="utf-8") as secret_file:
        secret = secret_file.read()
    set_secret(secret_name, secret)
    os.remove(file_path)
    return secret


def create_gmail_service(
    credentials_file: str | None = None,
    token_file: str | None = None,
    *,
    allow_interactive: bool = True,
) -> Any:
    credentials = None
    try:
        token_json = _load_or_migrate_secret(
            GMAIL_TOKEN_SECRET, token_file
        )
        credentials_json = _load_or_migrate_secret(
            GMAIL_CREDENTIALS_SECRET, credentials_file
        )

        if token_json:
            credentials = Credentials.from_authorized_user_info(
                json.loads(token_json), scopes=[GMAIL_READONLY_SCOPE]
            )

        if credentials is None or not credentials.valid:
            if credentials and credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())
            else:
                if not allow_interactive:
                    raise GmailError(
                        "Gmail authorization is unavailable; authorize the listener first"
                    )
                if not credentials_json:
                    raise GmailError(
                        "Gmail OAuth credentials are not available"
                    )
                flow = InstalledAppFlow.from_client_config(
                    json.loads(credentials_json),
                    scopes=[GMAIL_READONLY_SCOPE],
                )
                credentials = flow.run_local_server(port=0)

            set_secret(GMAIL_TOKEN_SECRET, credentials.to_json())
    except (FileNotFoundError, ValueError, RefreshError, json.JSONDecodeError) as exc:
        raise GmailError(f"Could not authorize Gmail: {exc}") from exc

    return build("gmail", "v1", credentials=credentials)


def load_pubsub_service_account_credentials(
    credentials_file: str | None,
) -> Any:
    service_account_json = _load_or_migrate_secret(
        PUBSUB_SERVICE_ACCOUNT_SECRET,
        credentials_file,
    )
    if not service_account_json:
        raise GmailError("Pub/Sub service-account credentials are not available")
    try:
        return service_account.Credentials.from_service_account_info(
            json.loads(service_account_json)
        )
    except (ValueError, json.JSONDecodeError) as exc:
        raise GmailError(
            f"Could not load Pub/Sub service-account credentials: {exc}"
        ) from exc


def download_gmail_attachments(
    service: Any,
    query: str,
    output_directory: str,
    max_results: int = 10,
) -> list[GmailAttachment]:
    try:
        response = (
            service.users()
            .messages()
            .list(userId="me", q=query, maxResults=max_results)
            .execute()
        )
    except HttpError as exc:
        raise GmailError(f"Could not search Gmail: {exc}") from exc
    messages = response.get("messages", [])
    attachments = []

    for message_summary in messages:
        message_id = message_summary["id"]
        attachments.extend(
            download_message_attachments(service, message_id, output_directory)
        )

    return attachments


def download_message_attachments(
    service: Any,
    message_id: str,
    output_directory: str,
) -> list[GmailAttachment]:
    message = _get_message(service, message_id)
    parts = [
        part
        for part in _iter_parts(message.get("payload", {}))
        if part.get("filename")
        and Path(part["filename"]).suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    if not parts:
        return []
    email_datetime = _get_email_datetime(message)
    received_datetime = _get_received_datetime(message)
    voicemail_date, voicemail_time = _get_voicemail_datetime(service, message_id, message)
    attachments = []
    for part in parts:
        filename = part["filename"]
        attachment_data = _get_attachment_data(service, message_id, part)
        safe_filename = Path(filename).name
        output_path = os.path.join(
            output_directory, f"{message_id[:12]}-{safe_filename}"
        )
        with open(output_path, "wb") as attachment_file:
            attachment_file.write(attachment_data)

        attachments.append(
            GmailAttachment(
                path=output_path,
                email_datetime=email_datetime,
                message_id=message_id,
                filename=filename,
                received_datetime=received_datetime,
                voicemail_date=voicemail_date,
                voicemail_time=voicemail_time,
            )
        )
    return attachments


def get_message_attachment(
    service: Any,
    message_id: str,
    filename: str,
) -> bytes | None:
    message = _get_message(service, message_id)
    matches = [
        part
        for part in _iter_parts(message.get("payload", {}))
        if part.get("filename")
        and Path(part["filename"]).name == filename
        and Path(filename).suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise GmailError("Multiple Gmail attachments have the same filename")
    return _get_attachment_data(service, message_id, matches[0])


def _get_message(service: Any, message_id: str) -> dict[str, Any]:
    try:
        return (
            service.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )
    except HttpError as exc:
        raise GmailError(f"Could not read Gmail message {message_id}: {exc}") from exc


def resolve_latest_message_ids(
    service: Any,
    message_ids: set[str],
) -> set[str]:
    thread_ids = {}
    for message_id in message_ids:
        try:
            message = (
                service.users()
                .messages()
                .get(
                    userId="me",
                    id=message_id,
                    format="metadata",
                    metadataHeaders=[],
                )
                .execute()
            )
        except HttpError as exc:
            if exc.resp.status == 404:
                continue
            raise GmailError(
                f"Could not read Gmail message metadata {message_id}: {exc}"
            ) from exc
        thread_id = message.get("threadId")
        if thread_id:
            thread_ids.setdefault(thread_id, set()).add(message_id)

    latest_message_ids = set()
    for thread_id, ids in thread_ids.items():
        try:
            thread = (
                service.users()
                .threads()
                .get(userId="me", id=thread_id, format="metadata")
                .execute()
            )
        except HttpError as exc:
            if exc.resp.status == 404:
                continue
            raise GmailError(
                f"Could not read Gmail thread {thread_id}: {exc}"
            ) from exc

        messages = thread.get("messages", [])
        latest_message = max(
            messages,
            key=lambda message: int(message.get("internalDate", "0")),
            default=None,
        )
        if latest_message:
            latest_message_ids.add(latest_message["id"])

    return latest_message_ids


def start_gmail_watch(service: Any, topic_name: str) -> dict[str, Any]:
    try:
        return (
            service.users()
            .watch(
                userId="me",
                body={
                    "topicName": topic_name,
                    "labelIds": ["INBOX"],
                    "labelFilterBehavior": "include",
                },
            )
            .execute()
        )
    except HttpError as exc:
        raise GmailError(f"Could not start Gmail watch: {exc}") from exc


def list_gmail_history(
    service: Any,
    start_history_id: str,
) -> list[dict[str, Any]]:
    history_records = []
    page_token = None
    while True:
        request = service.users().history().list(
            userId="me",
            startHistoryId=start_history_id,
            historyTypes=["messageAdded", "labelAdded"],
            labelId="INBOX",
            pageToken=page_token,
        )
        try:
            response = request.execute()
        except HttpError as exc:
            if exc.resp.status == 404:
                raise GmailHistoryExpired(
                    f"Gmail history {start_history_id} is no longer available"
                ) from exc
            raise GmailError(
                f"Could not read Gmail history from {start_history_id}: {exc}"
            ) from exc
        history_records.extend(response.get("history", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return history_records


def find_recent_voicemail_message_ids(
    service: Any,
    lookback_days: int = 7,
) -> set[str]:
    try:
        response = (
            service.users()
            .messages()
            .list(
                userId="me",
                q=f"subject:voicemail newer_than:{lookback_days}d",
                maxResults=500,
            )
            .execute()
        )
    except HttpError as exc:
        raise GmailError(f"Could not recover recent Gmail messages: {exc}") from exc
    return {
        message["id"]
        for message in response.get("messages", [])
        if message.get("id")
    }


def _iter_parts(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield payload
    for part in payload.get("parts", []):
        yield from _iter_parts(part)


def _get_attachment_data(service: Any, message_id: str, part: dict[str, Any]) -> bytes:
    body = part.get("body", {})
    encoded_data = body.get("data")
    if encoded_data:
        return base64.urlsafe_b64decode(encoded_data)

    attachment_id = body.get("attachmentId")
    if not attachment_id:
        raise GmailError(
            f"Attachment '{part.get('filename', '')}' has no downloadable data"
        )

    try:
        attachment = (
            service.users()
            .messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
            .execute()
        )
    except HttpError as exc:
        raise GmailError(
            f"Could not download Gmail attachment {attachment_id}: {exc}"
        ) from exc
    return base64.urlsafe_b64decode(attachment["data"])


def _get_email_datetime(message: dict[str, Any]) -> datetime.datetime:
    headers = message.get("payload", {}).get("headers", [])
    date_header = next(
        (
            header["value"]
            for header in headers
            if header.get("name", "").lower() == "date"
        ),
        None,
    )
    if date_header:
        parsed = parsedate_to_datetime(date_header)
        if parsed is not None:
            return parsed

    internal_date = message.get("internalDate")
    if internal_date:
        return datetime.datetime.fromtimestamp(
            int(internal_date) / 1000, tz=datetime.timezone.utc
        )

    raise GmailError("Gmail message has no usable Date header or internalDate")


def _get_received_datetime(message: dict[str, Any]) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromtimestamp(
            int(message["internalDate"]) / 1000, tz=datetime.timezone.utc
        ).astimezone()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        logging.warning("Gmail internalDate unavailable or invalid; received time is unknown")
        return None


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _get_voicemail_datetime(
    service: Any, message_id: str, message: dict[str, Any]
) -> tuple[str | None, str | None]:
    parts = list(_iter_parts(message.get("payload", {})))
    for mime_type in ("text/plain", "text/html"):
        for part in parts:
            if part.get("mimeType", "").lower() != mime_type or part.get("filename"):
                continue
            body = part.get("body", {})
            if not body.get("data") and not body.get("attachmentId"):
                continue
            content_type = Message()
            for header in part.get("headers", []):
                if header.get("name", "").lower() == "content-type":
                    content_type["Content-Type"] = header["value"]
                    break
            charset = content_type.get_content_charset() or "utf-8"
            try:
                text = _get_attachment_data(service, message_id, part).decode(charset)
            except (LookupError, UnicodeDecodeError):
                logging.warning("Could not decode Gmail message body using %s", charset)
                continue
            if mime_type == "text/html":
                parser = _HTMLText()
                parser.feed(text)
                text = " ".join(parser.parts)
            else:
                text = re.sub(r"(?m)^\s*(?:>\s*)+", "", text)
            text = " ".join(text.split())
            section = re.search(r"\bcall\s+information\b", text, re.IGNORECASE)
            if not section:
                continue
            match = re.search(
                r"\bdate\s*[|:]?\s*([a-z]+\s+\d{1,2},\s*\d{4})"
                r"\s+time\s*[|:]?\s*(\d{1,2}:\d{2}\s*[ap]m)\b",
                text[section.end():],
                re.IGNORECASE,
            )
            if match:
                date, time = match.groups()
                try:
                    datetime.datetime.strptime(date, "%B %d, %Y")
                    datetime.datetime.strptime(time, "%I:%M %p")
                except ValueError:
                    pass
                else:
                    return date, time
            logging.warning("Could not read a valid voicemail date and time from call information")
    return None, None


def create_gmail_temp_directory() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="buzz-gmail-")
