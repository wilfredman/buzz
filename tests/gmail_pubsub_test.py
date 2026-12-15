import datetime
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from buzz.gmail import GmailHistoryExpired
from buzz.gmail_pubsub import (
    GmailHistoryProcessor,
    listen_to_gmail_pubsub,
    process_reprocess_requests,
    watch_renewal_delay,
)


class FakeTaskRunner:
    def __init__(self):
        self.tasks = []

    def run(self, tasks):
        self.tasks.extend(tasks)


def test_history_processor_transcribes_new_message(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda service, history_id: [
            {
                "messagesAdded": [{"message": {"id": "message-1"}}],
                "labelsAdded": [{"message": {"id": "message-2"}}],
            }
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, message_ids: {"message-2"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.download_message_attachments",
        lambda service, message_id, output_directory: [
            SimpleNamespace(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            )
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_transcription_task",
        lambda file_path,
        email_datetime,
        filename,
        output_directory,
        model_size,
        prompt,
        gmail_message_id: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )

    processor.process_history_id("101")

    assert len(runner.tasks) == 1
    for task in runner.tasks:
        assert task[0].endswith("voicemail.mp3")
        assert task[1] == datetime.datetime(2026, 12, 11, 10, 30)
        assert task[2] == "voicemail.mp3"
        assert task[3] == str(tmp_path)
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "history_id": "101"
    }


def test_history_processor_deduplicates_message_ids(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda service, history_id: [
            {"messagesAdded": [{"message": {"id": "message-1"}}]}
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, message_ids: {"message-1"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.download_message_attachments",
        lambda service, message_id, output_directory: [
            SimpleNamespace(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            )
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_transcription_task",
        lambda file_path,
        email_datetime,
        filename,
        output_directory,
        model_size,
        prompt,
        gmail_message_id: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )

    processor.process_history_id("101")
    processor.process_history_id("102")

    assert len(runner.tasks) == 1


def test_history_processor_keeps_failed_message_unprocessed(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda service, history_id: [
            {"messagesAdded": [{"message": {"id": "message-1"}}]}
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, message_ids: {"message-1"},
    )

    def fail_transcription(message_ids):
        raise RuntimeError("transcription failed")

    monkeypatch.setattr(processor, "_transcribe_messages", fail_transcription)

    try:
        processor.process_history_id("101")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Expected RuntimeError")

    assert "message-1" not in processor.processed_message_ids


def test_history_processor_recovers_expired_history(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda service, history_id: (_ for _ in ()).throw(
            GmailHistoryExpired("expired")
        ),
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.find_recent_voicemail_message_ids",
        lambda service: {"message-1"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, message_ids: {"message-1"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.download_message_attachments",
        lambda service, message_id, output_directory: [
            SimpleNamespace(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            )
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_transcription_task",
        lambda file_path,
        email_datetime,
        filename,
        output_directory,
        model_size,
        prompt,
        gmail_message_id: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )

    processor.process_history_id("101")

    assert len(runner.tasks) == 1
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "history_id": "101"
    }


def test_history_processor_reconciles_existing_voicemails(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    processed_file = tmp_path / "history.processed.json"
    processed_file.write_text(
        json.dumps({"message_ids": ["processed-message"]}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.find_recent_voicemail_message_ids",
        lambda service, lookback_days: {
            "processed-message",
            "existing-message",
        },
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, message_ids: {"existing-message"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.download_message_attachments",
        lambda service, message_id, output_directory: [
            SimpleNamespace(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            )
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_transcription_task",
        lambda file_path,
        email_datetime,
        filename,
        output_directory,
        model_size,
        prompt,
        gmail_message_id: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )

    processor.reconcile_recent_voicemails()

    assert len(runner.tasks) == 1
    assert "existing-message" in processor.processed_message_ids
    assert "processed-message" in processor.processed_message_ids


def test_history_processor_deduplicates_concurrent_delivery(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda service, history_id: [
            {"messagesAdded": [{"message": {"id": "message-1"}}]}
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, message_ids: {"message-1"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.download_message_attachments",
        lambda service, message_id, output_directory: [
            SimpleNamespace(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            )
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_transcription_task",
        lambda file_path,
        email_datetime,
        filename,
        output_directory,
        model_size,
        prompt,
        gmail_message_id: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(processor.process_history_id, "101"),
            executor.submit(processor.process_history_id, "102"),
        ]
        for future in futures:
            future.result()

    assert len(runner.tasks) == 1


def test_history_processor_reprocesses_exact_message(monkeypatch, tmp_path):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    processed_file = tmp_path / "history.processed.json"
    processed_file.write_text(
        json.dumps({"message_ids": ["message-1"]}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        "buzz.gmail_pubsub.download_message_attachments",
        lambda service, message_id, output_directory: [
            SimpleNamespace(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            )
        ],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_transcription_task",
        lambda file_path,
        email_datetime,
        filename,
        output_directory,
        model_size,
        prompt,
        gmail_message_id: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )

    processor.reprocess_message_id("message-1")

    assert len(runner.tasks) == 1


def test_reprocess_exact_message_keeps_id_unprocessed_on_failure(
    monkeypatch, tmp_path
):
    state_file = tmp_path / "history.json"
    state_file.write_text(
        json.dumps({"history_id": "100"}),
        encoding="utf-8",
    )
    processed_file = tmp_path / "history.processed.json"
    processed_file.write_text(
        json.dumps({"message_ids": ["message-1"]}),
        encoding="utf-8",
    )
    runner = FakeTaskRunner()
    processor = GmailHistoryProcessor(
        service=object(),
        state_file=str(state_file),
        output_directory=str(tmp_path),
        task_runner=runner,
    )

    monkeypatch.setattr(
        processor,
        "_transcribe_messages",
        lambda message_ids: (_ for _ in ()).throw(
            RuntimeError("transcription failed")
        ),
    )

    try:
        processor.reprocess_message_id("message-1")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Expected RuntimeError")

    assert "message-1" not in processor.processed_message_ids


class FakeMessage:
    def __init__(self):
        self.data = json.dumps({"historyId": "101"}).encode("utf-8")
        self.acked = False
        self.nacked = False

    def ack(self):
        self.acked = True

    def nack(self):
        self.nacked = True


class FakeFuture:
    def result(self):
        return None


class FakeSubscriber:
    def __init__(self):
        self.callback = None

    def subscribe(self, subscription_path, callback):
        assert subscription_path == "projects/test/subscriptions/buzz"
        self.callback = callback
        return FakeFuture()


def test_pubsub_listener_acknowledges_notification():
    subscriber = FakeSubscriber()
    processor = SimpleNamespace(process_history_id=lambda history_id: None)
    message = FakeMessage()

    listen_to_gmail_pubsub(subscriber, "projects/test/subscriptions/buzz", processor)
    subscriber.callback(message)

    assert message.acked
    assert not message.nacked


def test_pubsub_listener_nacks_callback_failure(monkeypatch):
    subscriber = FakeSubscriber()
    processor = SimpleNamespace(
        process_history_id=lambda history_id: (_ for _ in ()).throw(
            RuntimeError("failed")
        )
    )
    message = FakeMessage()
    monkeypatch.setattr(
        "buzz.gmail_pubsub.logging.exception",
        lambda message: None,
    )

    listen_to_gmail_pubsub(subscriber, "projects/test/subscriptions/buzz", processor)
    try:
        subscriber.callback(message)
    except RuntimeError:
        pass
    else:
        raise AssertionError("Expected RuntimeError")

    assert not message.acked
    assert message.nacked


def test_watch_renewal_delay_uses_expiration(monkeypatch):
    monkeypatch.setattr("buzz.gmail_pubsub.time.time", lambda: 1000)

    delay = watch_renewal_delay(
        {"expiration": str(int((1000 + 7 * 24 * 60 * 60) * 1000))}
    )

    assert delay == 6 * 24 * 60 * 60


def test_process_reprocess_requests(monkeypatch, tmp_path):
    request_directory = tmp_path / ".gmail-reprocess-requests"
    request_directory.mkdir()
    (request_directory / "request.json").write_text(
        json.dumps({"message_id": "message-1"}),
        encoding="utf-8",
    )
    processed = []
    processor = SimpleNamespace(
        reprocess_message_id=lambda message_id: processed.append(message_id)
    )

    process_reprocess_requests(processor, request_directory)

    assert processed == ["message-1"]
    assert not (request_directory / "request.json").exists()
