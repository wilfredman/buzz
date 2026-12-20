import argparse
import base64
import datetime
import logging
import os
import re
import tempfile
import json
import math
import random
import threading
import time
import webbrowser
from dataclasses import dataclass
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

from google.auth.transport.requests import Request
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.oauth2.credentials import Credentials
from google.oauth2 import service_account
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest
from keyring.errors import KeyringError
from oauthlib.oauth2 import OAuth2Error
from requests.exceptions import RequestException

from buzz.store.keyring_store import get_secret, set_secret
from buzz.transcript_text import extract_phone_number
from buzz.transcriber.transcriber import SUPPORTED_EXTENSIONS


GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_CREDENTIALS_SECRET = "gmail.oauth.credentials"
GMAIL_TOKEN_SECRET = "gmail.oauth.token"
PUBSUB_SERVICE_ACCOUNT_SECRET = "gmail.pubsub.service_account"


class GmailError(RuntimeError):
    pass


class GmailHistoryExpired(GmailError):
    pass


def is_gmail_rate_limit_error(error: BaseException) -> bool:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, HttpError):
            if current.resp.status == 429:
                return True
            if current.resp.status == 403:
                try:
                    payload = json.loads(current.content)
                    errors = payload["error"]["errors"]
                    return any(
                        item.get("reason") in {
                            "rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded",
                        }
                        for item in errors
                    )
                except (ValueError, KeyError, TypeError, AttributeError):
                    return False
        current = current.__cause__
    return False


class GmailRequestLimiter:
    def __init__(self, stop_event: threading.Event) -> None:
        self.stop_event = stop_event
        self.lock = threading.Lock()
        self.next_request = 0.0
        self.cooldown_until = 0.0
        self.failures = 0
        self.successes = 0

    def wait(self) -> None:
        while True:
            if self.stop_event.is_set():
                raise InterruptedError("Gmail request interrupted")
            with self.lock:
                now = time.monotonic()
                delay = max(self.next_request, self.cooldown_until) - now
                if delay <= 0:
                    self.next_request = now + 1
                    return
            if self.stop_event.wait(delay):
                raise InterruptedError("Gmail request interrupted")

    def rate_limited(self, error: HttpError) -> None:
        with self.lock:
            delay = min(300, 60 * 2 ** min(self.failures, 3)) + random.uniform(0, 5)
            retry_after = error.resp.get("retry-after")
            if retry_after:
                try:
                    retry_seconds = float(retry_after)
                    if not math.isfinite(retry_seconds):
                        raise ValueError("Non-finite Retry-After")
                    delay = max(delay, retry_seconds)
                except ValueError:
                    try:
                        retry_time = parsedate_to_datetime(retry_after).timestamp()
                        delay = max(delay, retry_time - time.time())
                    except (TypeError, ValueError, OverflowError, OSError):
                        logging.warning("Invalid Gmail Retry-After header")
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + delay)
            self.failures += 1
            self.successes = 0
        logging.warning("Gmail quota exceeded; pausing listener requests for %.0f seconds", delay)

    def succeeded(self) -> None:
        with self.lock:
            self.successes += 1
            if self.successes >= 10:
                self.failures = 0
                self.successes = 0


class _RateLimitedRequest(HttpRequest):
    def __init__(self, *args: Any, limiter: GmailRequestLimiter, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.limiter = limiter

    def execute(self, http: Any = None, num_retries: int = 0) -> Any:
        self.limiter.wait()
        try:
            response = super().execute(http=http, num_retries=num_retries)
        except HttpError as exc:
            if is_gmail_rate_limit_error(exc):
                self.limiter.rate_limited(exc)
            raise
        self.limiter.succeeded()
        return response


def _rate_limited_request_builder(limiter: GmailRequestLimiter) -> type[HttpRequest]:
    class BoundRateLimitedRequest(_RateLimitedRequest):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, limiter=limiter, **kwargs)

    return BoundRateLimitedRequest


@dataclass
class GmailAttachment:
    path: str
    email_datetime: datetime.datetime
    message_id: str
    filename: str
    received_datetime: datetime.datetime | None = None
    voicemail_date: str | None = None
    voicemail_time: str | None = None
    voicemail_priority: str | None = None
    caller_id: str | None = None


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
    request_limiter: GmailRequestLimiter | None = None,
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

    if request_limiter is not None:
        return build(
            "gmail", "v1", credentials=credentials,
            requestBuilder=_rate_limited_request_builder(request_limiter),
        )
    return build("gmail", "v1", credentials=credentials)


def reauthorize_gmail() -> None:
    try:
        credentials_json = get_secret(GMAIL_CREDENTIALS_SECRET)
    except (KeyringError, OSError) as exc:
        logging.warning("Could not read Gmail client credentials (%s)", type(exc).__name__)
        raise GmailError("Could not read Gmail OAuth client credentials") from exc
    if not credentials_json:
        raise GmailError("Gmail OAuth client credentials are not available in Credential Manager")

    # OAuth debug logging can include authorization codes and tokens.
    for logger_name in ("requests_oauthlib", "oauthlib", "google_auth_oauthlib"):
        logging.getLogger(logger_name).setLevel(logging.WARNING)

    try:
        client_config = json.loads(credentials_json)
        if not isinstance(client_config, dict) or any(
            key in client_config and not isinstance(client_config[key], dict)
            for key in ("web", "installed")
        ):
            raise ValueError("Invalid OAuth client configuration")
        flow = InstalledAppFlow.from_client_config(
            client_config, scopes=[GMAIL_READONLY_SCOPE],
        )
        credentials = flow.run_local_server(
            port=0, prompt="consent", authorization_prompt_message=None,
            timeout_seconds=180,
        )
    except (
        ValueError, OSError, webbrowser.Error, WSGITimeoutError,
        OAuth2Error, GoogleAuthError, RequestException,
    ) as exc:
        logging.warning("Gmail sign-in failed (%s)", type(exc).__name__)
        raise GmailError("Gmail sign-in failed, was cancelled, or timed out") from exc

    if not credentials.refresh_token:
        raise GmailError("Google did not provide a refresh token; Gmail was not reconnected")
    try:
        set_secret(GMAIL_TOKEN_SECRET, credentials.to_json())
    except (KeyringError, OSError) as exc:
        logging.warning("Could not save Gmail credentials (%s)", type(exc).__name__)
        raise GmailError("Could not save the new Gmail token") from exc


def run_gmail_reauthorization(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="buzz gmail-reauthorize")
    parser.parse_args(argv)
    try:
        reauthorize_gmail()
    except GmailError as exc:
        logging.error("%s", exc)
        print(f"Error: {exc}")
        return 1
    return 0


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
    voicemail_date, voicemail_time, voicemail_priority, caller_id = _get_voicemail_metadata(
        service, message_id, message
    )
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
                voicemail_priority=voicemail_priority,
                caller_id=caller_id,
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
        if data.strip():
            self.parts.append(data.strip())

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th"):
            self.parts.append("|")
        elif tag in ("tr", "p", "div", "br"):
            self.parts.append("\n")


def _get_voicemail_metadata(
    service: Any, message_id: str, message: dict[str, Any]
) -> tuple[str | None, str | None, str | None, str | None]:
    parts = list(_iter_parts(message.get("payload", {})))
    voicemail_date = voicemail_time = voicemail_priority = caller_id = None
    found_section = False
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
            if caller_id is None:
                caller_match = re.search(
                    r"(?im)^[ \t]*caller(?:[ \t]*id)?[ \t]*(?:[|:][ \t]*)?([^\n|]*)",
                    text,
                )
                if caller_match:
                    caller_id = extract_phone_number(caller_match.group(1)) or None
            section = re.search(r"\bcall\s+information\b", text, re.IGNORECASE)
            if not section:
                continue
            found_section = True
            section_text = text[section.end():]
            if voicemail_priority is None:
                priority_match = re.search(
                    r"\bpriority[ \t]*(?:[|:][ \t]*)?([a-z][a-z-]*)\b",
                    section_text, re.IGNORECASE,
                )
                if priority_match:
                    voicemail_priority = priority_match.group(1)
            text = " ".join(section_text.split())
            match = re.search(
                r"\bdate\s*[|:]?\s*([a-z]+\s+\d{1,2},\s*\d{4})"
                r"[\s|]+time\s*[|:]?\s*(\d{1,2}:\d{2}\s*[ap]m)\b",
                text,
                re.IGNORECASE,
            )
            if match and voicemail_date is None:
                date, time = match.groups()
                try:
                    datetime.datetime.strptime(date, "%B %d, %Y")
                    datetime.datetime.strptime(time, "%I:%M %p")
                except ValueError:
                    pass
                else:
                    voicemail_date, voicemail_time = date, time
            if voicemail_date and voicemail_priority and caller_id:
                return voicemail_date, voicemail_time, voicemail_priority, caller_id
    if voicemail_date is None and found_section:
        logging.warning("Could not read a valid voicemail date and time from call information")
    return voicemail_date, voicemail_time, voicemail_priority, caller_id


def get_message_voicemail_priority(service: Any, message_id: str) -> str | None:
    message = _get_message(service, message_id)
    return _get_voicemail_metadata(service, message_id, message)[2]


def get_message_caller_id(service: Any, message_id: str) -> str | None:
    message = _get_message(service, message_id)
    return _get_voicemail_metadata(service, message_id, message)[3]


def create_gmail_temp_directory() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="buzz-gmail-")
