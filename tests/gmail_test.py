import base64
import datetime
from unittest.mock import MagicMock

import pytest

from buzz.gmail import (
    GmailError,
    _load_or_migrate_secret,
    create_gmail_service,
    download_gmail_attachments,
    get_message_attachment,
    resolve_latest_message_ids,
)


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
