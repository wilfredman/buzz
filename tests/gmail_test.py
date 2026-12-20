import base64
import datetime
import json
import logging
from unittest.mock import MagicMock

import pytest
from google.auth.credentials import AnonymousCredentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest
from httplib2 import Response

from buzz import gmail
from buzz.gmail import (
    GmailError,
    GmailRequestLimiter,
    _RateLimitedRequest,
    _load_or_migrate_secret,
    _rate_limited_request_builder,
    create_gmail_service,
    download_gmail_attachments,
    download_message_attachments,
    get_message_attachment,
    is_gmail_rate_limit_error,
    resolve_latest_message_ids,
)


@pytest.fixture
def restore_oauth_log_levels(monkeypatch):
    for name in ("requests_oauthlib", "oauthlib", "google_auth_oauthlib"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)


@pytest.mark.usefixtures("restore_oauth_log_levels")
def test_reauthorize_gmail_saves_fresh_credentials(monkeypatch):
    client_config = {"installed": {"client_id": "test-client"}}
    credentials = MagicMock(refresh_token="new-refresh-token")
    credentials.to_json.return_value = '{"refresh_token": "new-refresh-token"}'
    flow = MagicMock()
    flow.run_local_server.return_value = credentials
    create_flow = MagicMock(return_value=flow)
    save = MagicMock()
    monkeypatch.setattr(gmail, "get_secret", lambda name: json.dumps(client_config))
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_config", create_flow)
    monkeypatch.setattr(gmail, "set_secret", save)

    gmail.reauthorize_gmail()

    create_flow.assert_called_once_with(client_config, scopes=[gmail.GMAIL_READONLY_SCOPE])
    flow.run_local_server.assert_called_once_with(
        port=0,
        prompt="consent",
        timeout_seconds=180,
        authorization_prompt_message=None,
    )
    save.assert_called_once_with(gmail.GMAIL_TOKEN_SECRET, credentials.to_json())


@pytest.mark.parametrize(
    "failure",
    [
        gmail.WSGITimeoutError("timed out"),
        gmail.OAuth2Error("sensitive authorization response"),
        OSError("browser unavailable"),
    ],
)
@pytest.mark.usefixtures("restore_oauth_log_levels")
def test_reauthorize_gmail_does_not_save_after_sign_in_failure(monkeypatch, caplog, failure):
    flow = MagicMock()
    flow.run_local_server.side_effect = failure
    save = MagicMock()
    monkeypatch.setattr(gmail, "get_secret", lambda name: "{}")
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_config", MagicMock(return_value=flow))
    monkeypatch.setattr(gmail, "set_secret", save)

    with pytest.raises(GmailError):
        gmail.reauthorize_gmail()

    save.assert_not_called()
    assert "sensitive authorization response" not in caplog.text


@pytest.mark.usefixtures("restore_oauth_log_levels")
def test_reauthorize_gmail_requires_refresh_token(monkeypatch):
    flow = MagicMock()
    flow.run_local_server.return_value = MagicMock(refresh_token=None)
    save = MagicMock()
    monkeypatch.setattr(gmail, "get_secret", lambda name: "{}")
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_config", MagicMock(return_value=flow))
    monkeypatch.setattr(gmail, "set_secret", save)

    with pytest.raises(GmailError, match="refresh token"):
        gmail.reauthorize_gmail()

    save.assert_not_called()


@pytest.mark.parametrize("client_secret", [None, "not-json", "null", '{"installed": null}'])
@pytest.mark.usefixtures("restore_oauth_log_levels")
def test_reauthorize_gmail_requires_valid_client_credentials(monkeypatch, client_secret):
    save = MagicMock()
    monkeypatch.setattr(gmail, "get_secret", lambda name: client_secret)
    monkeypatch.setattr(gmail, "set_secret", save)

    with pytest.raises(GmailError):
        gmail.reauthorize_gmail()

    save.assert_not_called()


def test_reauthorize_gmail_reports_client_storage_failure(monkeypatch):
    monkeypatch.setattr(gmail, "get_secret", MagicMock(side_effect=OSError("keyring unavailable")))

    with pytest.raises(GmailError, match="Could not read"):
        gmail.reauthorize_gmail()


@pytest.mark.usefixtures("restore_oauth_log_levels")
def test_reauthorize_gmail_reports_storage_failure(monkeypatch):
    flow = MagicMock()
    flow.run_local_server.return_value = MagicMock(refresh_token="new-refresh-token")
    monkeypatch.setattr(gmail, "get_secret", lambda name: "{}")
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_config", MagicMock(return_value=flow))
    monkeypatch.setattr(gmail, "set_secret", MagicMock(side_effect=OSError("keyring unavailable")))

    with pytest.raises(GmailError, match="Could not save"):
        gmail.reauthorize_gmail()


def test_run_gmail_reauthorization_returns_failure_without_logging_details(monkeypatch, caplog):
    monkeypatch.setattr(
        gmail, "reauthorize_gmail", MagicMock(side_effect=GmailError("sign-in failed"))
    )

    assert gmail.run_gmail_reauthorization([]) == 1
    assert "sign-in failed" in caplog.text


def _http_error(status, reason):
    return HttpError(
        Response({"status": str(status)}),
        json.dumps({"error": {"errors": [{"reason": reason}], "message": reason}}).encode(),
    )


def test_gmail_rate_limiter_paces_requests_and_pauses_after_quota(monkeypatch):
    clock = [100.0]

    class StopEvent:
        def is_set(self):
            return False

        def wait(self, delay):
            clock[0] += delay
            return False

    monkeypatch.setattr("buzz.gmail.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("buzz.gmail.random.uniform", lambda low, high: 0)
    limiter = GmailRequestLimiter(StopEvent())
    limiter.wait()
    limiter.wait()
    assert clock[0] == 101.0
    limiter.rate_limited(_http_error(403, "rateLimitExceeded"))
    limiter.wait()
    assert clock[0] == 161.0
    limiter.rate_limited(_http_error(403, "rateLimitExceeded"))
    limiter.wait()
    assert clock[0] == 281.0


def test_gmail_request_limiter_intercepts_quota_errors(monkeypatch):
    limiter = MagicMock()
    error = _http_error(403, "rateLimitExceeded")
    monkeypatch.setattr(HttpRequest, "execute", lambda *args, **kwargs: (_ for _ in ()).throw(error))
    request = _RateLimitedRequest(
        MagicMock(), lambda response, content: None, "https://example.invalid",
        limiter=limiter,
    )
    with pytest.raises(HttpError):
        request.execute()
    limiter.wait.assert_called_once()
    limiter.rate_limited.assert_called_once_with(error)
    assert is_gmail_rate_limit_error(GmailError("wrapped")) is False
    try:
        raise GmailError("wrapped") from error
    except GmailError as wrapped:
        assert is_gmail_rate_limit_error(wrapped)
    assert not is_gmail_rate_limit_error(_http_error(403, "forbidden"))
    assert is_gmail_rate_limit_error(_http_error(429, "tooManyRequests"))
    limiter.reset_mock()
    forbidden = _http_error(403, "forbidden")
    monkeypatch.setattr(
        HttpRequest, "execute", lambda *args, **kwargs: (_ for _ in ()).throw(forbidden)
    )
    with pytest.raises(HttpError):
        request.execute()
    limiter.rate_limited.assert_not_called()


def test_gmail_requests_share_quota_cooldown_and_honor_retry_after(monkeypatch):
    clock = [0.0]

    class StopEvent:
        def is_set(self):
            return False

        def wait(self, delay):
            clock[0] += delay
            return False

    monkeypatch.setattr("buzz.gmail.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("buzz.gmail.random.uniform", lambda low, high: 0)
    limiter = GmailRequestLimiter(StopEvent())
    error = _http_error(403, "rateLimitExceeded")
    error.resp["retry-after"] = "90"
    calls = []

    def execute(*args, **kwargs):
        calls.append(clock[0])
        if len(calls) == 1:
            raise error
        return {"ok": True}

    monkeypatch.setattr(HttpRequest, "execute", execute)
    first = _RateLimitedRequest(MagicMock(), None, "https://example.invalid", limiter=limiter)
    second = _RateLimitedRequest(MagicMock(), None, "https://example.invalid", limiter=limiter)
    with pytest.raises(HttpError):
        first.execute()
    assert second.execute() == {"ok": True}
    assert calls == [0, 90]


def test_gmail_limiter_wait_is_interruptible():
    event = MagicMock()
    event.is_set.return_value = True
    with pytest.raises(InterruptedError):
        GmailRequestLimiter(event).wait()


def test_gmail_service_installs_limiter_for_all_requests(monkeypatch):
    credentials = MagicMock(valid=True)
    monkeypatch.setattr("buzz.gmail._load_or_migrate_secret", lambda *args: "{}")
    monkeypatch.setattr(
        "buzz.gmail.Credentials.from_authorized_user_info", lambda *args, **kwargs: credentials
    )
    build = MagicMock(return_value=object())
    monkeypatch.setattr("buzz.gmail.build", build)
    limiter = GmailRequestLimiter(MagicMock())
    create_gmail_service(request_limiter=limiter)
    builder = build.call_args.kwargs["requestBuilder"]
    request = builder(MagicMock(), None, "https://example.invalid")
    assert isinstance(request, _RateLimitedRequest)
    assert request.limiter is limiter


def test_gmail_limiter_is_shared_by_nested_discovery_resources(monkeypatch):
    limiter = MagicMock()
    monkeypatch.setattr(HttpRequest, "execute", lambda *args, **kwargs: {"ok": True})
    service = build(
        "gmail", "v1", credentials=AnonymousCredentials(), static_discovery=True,
        requestBuilder=_rate_limited_request_builder(limiter),
    )
    service.users().messages().get(userId="me", id="message").execute()
    service.users().history().list(userId="me", startHistoryId="1").execute()
    assert limiter.wait.call_count == 2
    assert limiter.succeeded.call_count == 2


class Request:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return self.response


class Messages:
    def list(self, **kwargs):
        assert kwargs["q"] == "subject:voicemail"
        assert kwargs["maxResults"] == 10
        return Request({"messages": [{"id": "message-123"}]})

    def get(self, **kwargs):
        assert kwargs["id"] == "message-123"
        return Request(
            {
                "payload": {
                    "headers": [
                        {
                            "name": "Date",
                            "value": "Thu, 11 Dec 2026 10:30:00 -0500",
                        }
                    ],
                    "parts": [
                        {
                            "filename": "voicemail.mp3",
                            "body": {
                                "data": base64.urlsafe_b64encode(b"voicemail").decode()
                            },
                        }
                    ],
                }
            }
        )


class Users:
    def messages(self):
        return Messages()


class Service:
    def users(self):
        return Users()


class ThreadRequest:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return self.response


class Threads:
    def get(self, **kwargs):
        assert kwargs["id"] == "thread-1"
        return ThreadRequest(
            {
                "messages": [
                    {"id": "older", "internalDate": "100"},
                    {"id": "latest", "internalDate": "200"},
                ]
            }
        )


class MetadataMessages:
    def get(self, **kwargs):
        return ThreadRequest({"threadId": "thread-1"})


class MetadataUsers:
    def messages(self):
        return MetadataMessages()

    def threads(self):
        return Threads()


class MetadataService:
    def users(self):
        return MetadataUsers()


def test_download_gmail_attachment_uses_email_date(tmp_path):
    attachments = download_gmail_attachments(
        service=Service(),
        query="subject:voicemail",
        output_directory=str(tmp_path),
        max_results=10,
    )

    assert len(attachments) == 1
    attachment = attachments[0]
    assert attachment.filename == "voicemail.mp3"
    assert attachment.email_datetime == datetime.datetime(
        2026, 12, 11, 10, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=-5))
    )
    assert (tmp_path / "message-123-voicemail.mp3").read_bytes() == b"voicemail"


@pytest.mark.parametrize("mime_type, body, priority", [
    ("text/plain", "> Call information\n> Date | November 05, 2026\n> Time | 01:53 PM\n"
     "> Length | 00:49\n> Priority | Normal", "Normal"),
    ("text/html", "<h2>Call information</h2><table><tr><td>Date</td>"
     "<td>November 05, 2026</td></tr><tr><td>Time</td><td>01:53 PM</td>"
     "</tr><tr><th>Priority</th>\r\n     <td>Urgent</td></tr></table>", "Urgent"),
])
def test_gmail_attachment_uses_received_time_and_call_information(
    tmp_path, mime_type, body, priority
):
    service = MagicMock()
    message = {
        "internalDate": "1793880000000",
        "payload": {
            "headers": [{"name": "Date", "value": "Wed, 4 Nov 2026 12:00:00 -0500"}],
            "parts": [
                {"mimeType": mime_type, "body": {"data": base64.urlsafe_b64encode(
                    body.encode("utf-8"),
                ).decode()}},
                {"filename": "voice.mp3", "body": {"data": base64.urlsafe_b64encode(
                    b"audio",
                ).decode()}},
            ],
        },
    }
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = message
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert attachment.received_datetime.astimezone(datetime.timezone.utc) == (
        datetime.datetime.fromtimestamp(1793880000, tz=datetime.timezone.utc)
    )
    assert attachment.email_datetime.date() == datetime.date(2026, 11, 4)
    assert attachment.voicemail_date == "November 05, 2026"
    assert attachment.voicemail_time == "01:53 PM"
    assert attachment.voicemail_priority == priority


def test_gmail_priority_can_be_read_without_valid_date(tmp_path):
    service = MagicMock()
    body = b"Call information\nDate | invalid\nPriority | High\nLength | 00:49"
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "internalDate": "1793880000000",
        "payload": {
            "parts": [
                {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(body).decode()}},
                {"filename": "voice.mp3", "body": {"data": "YXVkaW8="}},
            ],
        },
    }
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert attachment.voicemail_priority == "High"
    assert attachment.voicemail_date is None


def test_gmail_priority_falls_back_to_html_when_plain_text_omits_it(tmp_path):
    service = MagicMock()
    plain = b"Call information\nDate | November 05, 2026\nTime | 01:53 PM"
    html = (
        b"<h2>Call information</h2><table><tr>"
        b"<td>Priority</td><td>High</td></tr></table>"
    )
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "internalDate": "1793880000000",
        "payload": {
            "parts": [
                {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(plain).decode()}},
                {"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(html).decode()}},
                {"filename": "voice.mp3", "body": {"data": "YXVkaW8="}},
            ],
        },
    }
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert attachment.voicemail_date == "November 05, 2026"
    assert attachment.voicemail_priority == "High"


@pytest.mark.parametrize(("mime_type", "body"), [
    ("text/plain", "Office phone 212-555-0000\nCaller 416 555-1234 <(416)%20555-1234>\n"
     "Call information\nDate | November 05, 2026\nTime | 01:53 PM\nPriority | Normal"),
    ("text/html", "<p>Office phone 212-555-0000</p><table><tr><th>Caller</th>\r\n"
     "<td><a href='tel:4165551234'>416 555-1234</a></td></tr></table>"
     "<h2>Call information</h2><table><tr><td>Priority</td><td>Normal</td></tr></table>"),
])
def test_gmail_reads_caller_id_from_caller_field(tmp_path, mime_type, body):
    service = MagicMock()
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "internalDate": "1793880000000",
        "payload": {"parts": [
            {"mimeType": mime_type, "body": {"data": base64.urlsafe_b64encode(
                body.encode(),
            ).decode()}},
            {"filename": "voice.mp3", "body": {"data": "YXVkaW8="}},
        ]},
    }
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert attachment.caller_id == "416 555-1234"


def test_gmail_does_not_use_unrelated_phone_as_caller_id(tmp_path):
    service = MagicMock()
    text = "Call information\nPriority | Normal\nOffice phone: 212-555-0000"
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "internalDate": "1793880000000",
        "payload": {"parts": [
            {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(
                text.encode(),
            ).decode()}},
            {"filename": "voice.mp3", "body": {"data": "YXVkaW8="}},
        ]},
    }
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert attachment.caller_id is None


def test_backfill_caller_id_preserves_existing_priority_and_transcript(tmp_path, monkeypatch):
    from buzz.gmail_priority import backfill_caller_ids

    original = "Gmail message ID: message-1\nPriority: Normal\n\nTranscript:\nOriginal text."
    path = tmp_path / "message.txt"
    path.write_text(original, encoding="utf-8")
    original_mtime = path.stat().st_mtime_ns
    monkeypatch.setattr("buzz.gmail_priority.get_message_caller_id", lambda service, mid: "416 555-1234")
    assert backfill_caller_ids(str(tmp_path), object()) == (1, 0, 0)
    content = path.read_text(encoding="utf-8")
    assert content == original.replace(
        "\n\nTranscript:", "\nCaller ID: 416 555-1234\n\nTranscript:"
    )
    assert path.stat().st_mtime_ns == original_mtime
    assert backfill_caller_ids(str(tmp_path), object()) == (0, 0, 0)


def test_backfill_priority_preserves_transcript_and_reuses_gmail_lookup(tmp_path, monkeypatch):
    from buzz.gmail_priority import backfill_priorities

    original = "Gmail message ID: message-1\r\n\r\nTranscript:\r\nOriginal text.\r\n"
    for name in ("first.txt", "second.txt"):
        (tmp_path / name).write_bytes(original.encode())
    (tmp_path / "unknown.txt").write_text(
        "Gmail message ID: message-2\n\nTranscript:\nUnknown.", encoding="utf-8"
    )
    calls = []

    def priority(service, message_id):
        calls.append(message_id)
        return "Urgent" if message_id == "message-1" else None

    monkeypatch.setattr("buzz.gmail_priority.get_message_voicemail_priority", priority)
    assert backfill_priorities(str(tmp_path), object()) == (2, 1, 0)
    assert calls == ["message-1", "message-2"]
    expected = original.replace("\r\n\r\nTranscript:", "\r\nPriority: Urgent\r\n\r\nTranscript:")
    assert (tmp_path / "first.txt").read_bytes() == expected.encode()
    assert (tmp_path / "second.txt").read_bytes() == expected.encode()
    assert backfill_priorities(str(tmp_path), object()) == (0, 1, 0)


def test_backfill_reports_gmail_errors_without_changing_transcript(tmp_path, monkeypatch, caplog):
    from buzz.gmail_priority import backfill_priorities

    path = tmp_path / "message.txt"
    content = "Gmail message ID: message-1\n\nTranscript:\nOriginal."
    path.write_text(content, encoding="utf-8")

    def fail(service, message_id):
        raise GmailError("Gmail unavailable")

    monkeypatch.setattr("buzz.gmail_priority.get_message_voicemail_priority", fail)
    assert backfill_priorities(str(tmp_path), object()) == (0, 0, 1)
    assert path.read_text(encoding="utf-8") == content
    assert "Gmail unavailable" in caplog.text


@pytest.mark.parametrize("internal_date", [None, "invalid"])
def test_gmail_unavailable_received_or_call_time_is_not_invented(
    tmp_path, caplog, internal_date
):
    service = MagicMock()
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "internalDate": internal_date,
        "payload": {
            "headers": [{"name": "Date", "value": "Wed, 4 Nov 2026 12:00:00 -0500"}],
            "parts": [
                {"mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode(
                    b"Call information Date | November 99, 2026 Time | 01:53 PM"
                ).decode()}},
                {"filename": "voice.mp3", "body": {"data": "YXVkaW8="}},
            ],
        },
    }
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert attachment.received_datetime is None
    assert attachment.voicemail_date is None
    assert attachment.voicemail_time is None
    assert "internalDate" in caplog.text
    assert "valid voicemail date and time" in caplog.text


def test_gmail_reads_nested_attachment_backed_html_body(tmp_path):
    service = MagicMock()
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "internalDate": "1793880000000",
        "payload": {
            "headers": [{"name": "Date", "value": "Wed, 4 Nov 2026 12:00:00 -0500"}],
            "parts": [{
                "mimeType": "multipart/alternative",
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": "bm8gY2FsbCBpbmZv"}},
                    {"mimeType": "text/html", "body": {"attachmentId": "body-id"}},
                ],
            }, {"filename": "voice.mp3", "body": {"data": "YXVkaW8="}}],
        },
    }
    html = (
        "<div>Call information</div><table><tr><td>Date</td>"
        "<td>November 05, 2026</td></tr><tr><td>Time</td>"
        "<td>01:53 PM</td></tr></table>"
    )
    service.users.return_value.messages.return_value.attachments.return_value.get.return_value.execute.return_value = {
        "data": base64.urlsafe_b64encode(html.encode()).decode()
    }
    attachment = download_message_attachments(service, "message-1", str(tmp_path))[0]
    assert (attachment.voicemail_date, attachment.voicemail_time) == (
        "November 05, 2026", "01:53 PM"
    )
    service.users.return_value.messages.return_value.attachments.return_value.get.assert_called_once_with(
        userId="me", messageId="message-1", id="body-id"
    )


def test_get_message_attachment_matches_original_filename():
    assert get_message_attachment(Service(), "message-123", "voicemail.mp3") == b"voicemail"
    assert get_message_attachment(Service(), "message-123", "other.mp3") is None


def test_get_message_attachment_fetches_external_attachment_data():
    service = MagicMock()
    messages = service.users.return_value.messages.return_value
    messages.get.return_value.execute.return_value = {
        "payload": {"parts": [{
            "filename": "voicemail.mp3", "body": {"attachmentId": "attachment-1"}
        }]}
    }
    messages.attachments.return_value.get.return_value.execute.return_value = {
        "data": base64.urlsafe_b64encode(b"original audio").decode()
    }

    assert get_message_attachment(service, "message-123", "voicemail.mp3") == b"original audio"
    messages.attachments.return_value.get.assert_called_once_with(
        userId="me", messageId="message-123", id="attachment-1"
    )


def test_get_message_attachment_rejects_duplicate_filenames():
    service = MagicMock()
    part = {
        "filename": "voicemail.mp3",
        "body": {"data": base64.urlsafe_b64encode(b"audio").decode()},
    }
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "payload": {"parts": [part, part]}
    }

    with pytest.raises(GmailError, match="Multiple Gmail attachments"):
        get_message_attachment(service, "message-123", "voicemail.mp3")


def test_noninteractive_gmail_service_does_not_start_authorization(monkeypatch):
    monkeypatch.setattr("buzz.gmail._load_or_migrate_secret", lambda *args: "")

    with pytest.raises(GmailError, match="authorize the listener first"):
        create_gmail_service(allow_interactive=False)


def test_resolve_latest_message_ids_uses_latest_thread_message():
    latest_ids = resolve_latest_message_ids(
        service=MetadataService(),
        message_ids={"older", "latest"},
    )

    assert latest_ids == {"latest"}


def test_load_or_migrate_secret_uses_keyring(monkeypatch):
    monkeypatch.setattr(
        "buzz.gmail.get_secret",
        lambda name: "stored-secret",
    )
    monkeypatch.setattr(
        "buzz.gmail.set_secret",
        lambda name, value: (_ for _ in ()).throw(
            AssertionError("set_secret should not be called")
        ),
    )

    assert _load_or_migrate_secret("test.secret", None) == "stored-secret"


def test_load_or_migrate_secret_moves_file_to_keyring(monkeypatch, tmp_path):
    secret_file = tmp_path / "secret.json"
    secret_file.write_text('{"secret": "value"}', encoding="utf-8")
    stored = {}
    monkeypatch.setattr("buzz.gmail.get_secret", lambda name: "")
    monkeypatch.setattr(
        "buzz.gmail.set_secret",
        lambda name, value: stored.update({name: value}),
    )

    result = _load_or_migrate_secret("test.secret", str(secret_file))

    assert result == '{"secret": "value"}'
    assert stored == {"test.secret": '{"secret": "value"}'}
    assert not secret_file.exists()
