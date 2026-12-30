import datetime
import hashlib
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QLockFile
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest
from httplib2 import Response

from buzz.gmail import (
    GmailAttachment, GmailError, GmailHistoryExpired, GmailRequestLimiter,
    _RateLimitedRequest,
)
from buzz.gmail_engine import GmailEngine
from buzz.gmail_job_queue import GmailJobQueue, run_gmail_jobs
from buzz.model_loader import ModelType, TranscriptionModel
from buzz.gmail_pubsub import (
    GmailHistoryProcessor,
    GmailWatchStatus,
    listen_to_gmail_pubsub,
    process_reprocess_requests,
    renew_gmail_watch,
    watch_reprocess_requests,
    watch_renewal_delay,
    run_gmail_listener,
    create_transcription_task,
)


class FakeTaskRunner:
    def __init__(self):
        self.tasks = []

    def run(self, tasks):
        self.tasks.extend(tasks)

    def prepare(self):
        pass


@pytest.mark.parametrize(
    ("engine", "expected"), [
        (GmailEngine.WHISPER, ModelType.WHISPER),
        (GmailEngine.FASTER_WHISPER, ModelType.FASTER_WHISPER),
    ],
)
def test_gmail_task_selects_configured_engine(monkeypatch, tmp_path, engine, expected):
    monkeypatch.setattr(TranscriptionModel, "get_local_model_path", lambda self: "model")
    task = create_transcription_task(
        "audio.mp3", None, "audio.mp3", str(tmp_path), model_engine=engine,
    )
    assert task.transcription_options.model.model_type == expected


def test_gmail_task_preserves_received_and_voicemail_metadata(monkeypatch, tmp_path):
    monkeypatch.setattr(TranscriptionModel, "get_local_model_path", lambda self: "model")
    received = datetime.datetime(2026, 11, 5, 14, tzinfo=datetime.timezone.utc)
    task = create_transcription_task(
        "audio.mp3", None, "audio.mp3", str(tmp_path),
        received_datetime=received,
        voicemail_date="November 05, 2026",
        voicemail_time="01:53 PM",
        voicemail_priority="Urgent",
        caller_id="416 555-1234",
    )
    options = task.file_transcription_options
    assert options.received_datetime == received
    assert options.voicemail_date == "November 05, 2026"
    assert options.voicemail_time == "01:53 PM"
    assert options.voicemail_priority == "Urgent"
    assert options.caller_id == "416 555-1234"


def test_listener_rejects_another_listener_for_the_same_subscription(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr("buzz.gmail_pubsub.user_data_dir", lambda name: str(tmp_path))
    subscription = "projects/project/subscriptions/buzz-gmail-transcripts"
    lock_id = hashlib.sha256(subscription.encode("utf-8")).hexdigest()
    lock = QLockFile(str(tmp_path / f"gmail-listener-{lock_id}.lock"))
    assert lock.tryLock(0)
    try:
        result = run_gmail_listener([
            "--credentials", "unused", "--token", "unused",
            "--project-id", "project", "--output-directory", str(tmp_path),
        ])
        assert result == 1
        assert "already using this subscription" in caplog.text
    finally:
        lock.unlock()


def test_listener_non_interactive_does_not_open_google_login(monkeypatch, tmp_path):
    from buzz.gmail import GmailError

    monkeypatch.setattr("buzz.gmail_pubsub.user_data_dir", lambda name: str(tmp_path))
    status_path = tmp_path / "watch.json"
    monkeypatch.setenv("BUZZ_GMAIL_WATCH_STATUS_FILE", str(status_path))
    calls = []

    def fail_authorization(credentials, token, *, allow_interactive, request_limiter):
        calls.append(allow_interactive)
        raise GmailError("authorization unavailable")

    monkeypatch.setattr("buzz.gmail_pubsub.create_gmail_service", fail_authorization)
    result = run_gmail_listener([
        "--credentials", "unused", "--token", "unused", "--non-interactive",
        "--project-id", "project", "--output-directory", str(tmp_path),
    ])
    assert result == 1
    assert calls == [False]
    assert json.loads(status_path.read_text(encoding="utf-8")) == {
        "state": "registration_failed", "error_type": "GmailError", "expiration": None
    }


@pytest.mark.parametrize("rate_limited_first", [False, True])
def test_listener_reports_successful_watch_registration(monkeypatch, tmp_path, rate_limited_first):
    status_path = tmp_path / "watch.json"
    monkeypatch.setenv("BUZZ_GMAIL_WATCH_STATUS_FILE", str(status_path))
    monkeypatch.setattr("buzz.gmail_pubsub.user_data_dir", lambda name: str(tmp_path))
    monkeypatch.setattr("buzz.gmail_pubsub.create_gmail_service", lambda *a, **k: object())
    watch_calls = []

    def start_watch(*args):
        watch_calls.append(True)
        if rate_limited_first and len(watch_calls) == 1:
            error = HttpError(
                Response({"status": "403"}),
                b'{"error":{"message":"quota","errors":[{"reason":"rateLimitExceeded"}]}}',
            )
            raise GmailError("quota") from error
        if rate_limited_first:
            assert json.loads(status_path.read_text(encoding="utf-8"))["state"] == "rate_limited"
        return {"historyId": "123", "expiration": "9999999999999"}

    monkeypatch.setattr("buzz.gmail_pubsub.start_gmail_watch", start_watch)
    engines = []

    def create_runner(size, engine):
        engines.append(engine)
        return SimpleNamespace(
            start=lambda: None, stop=lambda: None, release_if_idle=lambda: None,
        )

    monkeypatch.setattr("buzz.gmail_pubsub.GmailTranscriptionRunner", create_runner)
    monkeypatch.setattr(
        "buzz.gmail_pubsub.create_pubsub_subscriber_client",
        lambda *args: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr("buzz.gmail_pubsub.run_gmail_jobs", lambda *args: None)
    seen = []
    processor_engines = []

    def listen(subscriber, subscription, processor, queue, worker, watch_status, observer):
        seen.append(json.loads(status_path.read_text(encoding="utf-8")))
        processor_engines.append(processor.model_engine)
        assert isinstance(watch_status, GmailWatchStatus)
        assert observer.is_alive()

    monkeypatch.setattr(
        "buzz.gmail_pubsub.listen_to_gmail_pubsub",
        listen,
    )

    result = run_gmail_listener([
        "--credentials", "unused", "--token", "unused",
        "--project-id", "project", "--output-directory", str(tmp_path),
        "--model-engine", "fasterwhisper",
    ])

    assert result == 0
    assert len(watch_calls) == (2 if rate_limited_first else 1)
    assert engines == [GmailEngine.FASTER_WHISPER]
    assert processor_engines == engines
    assert seen == [{
        "state": "registered", "error_type": "", "expiration": "9999999999999"
    }]


def test_listener_reports_watch_registration_failure(monkeypatch, tmp_path):
    from buzz.gmail import GmailError

    status_path = tmp_path / "watch.json"
    monkeypatch.setenv("BUZZ_GMAIL_WATCH_STATUS_FILE", str(status_path))
    monkeypatch.setattr("buzz.gmail_pubsub.user_data_dir", lambda name: str(tmp_path))
    monkeypatch.setattr("buzz.gmail_pubsub.create_gmail_service", lambda *a, **k: object())

    def fail(*args):
        raise GmailError("watch registration denied")

    monkeypatch.setattr("buzz.gmail_pubsub.start_gmail_watch", fail)
    result = run_gmail_listener([
        "--credentials", "unused", "--token", "unused",
        "--project-id", "project", "--output-directory", str(tmp_path),
    ])
    assert result == 1
    assert json.loads(status_path.read_text(encoding="utf-8")) == {
        "state": "registration_failed", "error_type": "GmailError", "expiration": None
    }


def test_watch_renewal_failure_and_recovery_are_reported(monkeypatch, tmp_path):
    from buzz.gmail import GmailError

    status_path = tmp_path / "watch.json"
    status = GmailWatchStatus(str(status_path))
    processor = SimpleNamespace(
        _lock=threading.Lock(), process_history_id=lambda history_id: None
    )

    class RunOnce:
        def __init__(self):
            self.calls = 0

        def wait(self, delay):
            self.calls += 1
            return self.calls > 1

    def fail(*args):
        raise GmailError("private provider details")

    monkeypatch.setattr("buzz.gmail_pubsub.start_gmail_watch", fail)
    renew_gmail_watch(object(), "topic", processor, RunOnce(), watch_status=status)
    assert json.loads(status_path.read_text(encoding="utf-8")) == {
        "state": "renewal_failed", "error_type": "GmailError", "expiration": None
    }

    monkeypatch.setattr(
        "buzz.gmail_pubsub.start_gmail_watch",
        lambda *args: {"historyId": "123", "expiration": "9999999999999"},
    )
    renew_gmail_watch(object(), "topic", processor, RunOnce(), watch_status=status)
    assert json.loads(status_path.read_text(encoding="utf-8"))["state"] == "registered"


def test_listener_rejects_another_listener_using_same_state(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr("buzz.gmail_pubsub.user_data_dir", lambda name: str(tmp_path))
    state = os.path.normcase(str((tmp_path / ".gmail-history.json").resolve()))
    lock_id = hashlib.sha256(state.encode("utf-8")).hexdigest()
    lock = QLockFile(str(tmp_path / f"gmail-queue-{lock_id}.lock"))
    assert lock.tryLock(0)
    try:
        result = run_gmail_listener([
            "--credentials", "unused", "--token", "unused",
            "--project-id", "project", "--output-directory", str(tmp_path),
        ])
        assert result == 1
        assert "already using this state file" in caplog.text
    finally:
        lock.unlock()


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
            GmailAttachment(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
                received_datetime=datetime.datetime(2026, 12, 11, 11, 0),
                voicemail_date="November 05, 2026",
                voicemail_time="01:53 PM",
                voicemail_priority="Urgent",
                caller_id="416 555-1234",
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
        gmail_message_id, model_engine=None, **kwargs: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
            kwargs,
        ),
    )

    processor.process_history_id("101")

    assert len(runner.tasks) == 1
    for task in runner.tasks:
        assert task[0].endswith("voicemail.mp3")
        assert task[1] == datetime.datetime(2026, 12, 11, 10, 30)
        assert task[2] == "voicemail.mp3"
        assert task[3] == str(tmp_path)
        assert task[7] == {
            "received_datetime": datetime.datetime(2026, 12, 11, 11, 0),
            "voicemail_date": "November 05, 2026",
            "voicemail_time": "01:53 PM",
            "voicemail_priority": "Urgent",
            "caller_id": "416 555-1234",
        }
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
            GmailAttachment(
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
        gmail_message_id, model_engine=None, **kwargs: (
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


def test_processed_ids_migrate_once_and_survive_restart(monkeypatch, tmp_path):
    state = tmp_path / "history.json"
    legacy = tmp_path / "history.processed.json"
    legacy.write_text(json.dumps({"message_ids": ["old-1", "old-2", "old-1"]}), encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    transcribed = []
    monkeypatch.setattr(processor, "_transcribe_messages", lambda ids: transcribed.extend(ids))

    processor.process_queued_message("old-1")
    processor.process_queued_message("new")
    assert transcribed == ["new"]
    assert legacy.exists()

    legacy.write_text("{invalid", encoding="utf-8")
    restarted = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    assert all(
        message_id in restarted.processed_message_ids for message_id in ("old-1", "old-2", "new")
    )
    monkeypatch.setattr(
        restarted, "_transcribe_messages",
        lambda ids: pytest.fail("A processed message was transcribed again"),
    )
    restarted.process_queued_message("new")


@pytest.mark.parametrize("invalid", ["{invalid", "{}", '{"message_ids": [null]}'])
def test_processed_ids_migration_failure_can_be_retried(tmp_path, invalid):
    state = tmp_path / "history.json"
    legacy = tmp_path / "history.processed.json"
    legacy.write_text(invalid, encoding="utf-8")
    with pytest.raises(GmailError, match="Invalid processed Gmail message state"):
        GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())

    legacy.write_text(json.dumps({"message_ids": ["old"]}), encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    assert "old" in processor.processed_message_ids


def test_processed_ids_migration_reports_unreadable_legacy_file(monkeypatch, tmp_path):
    legacy = tmp_path / "history.processed.json"
    read_text = Path.read_text

    def fail_read(path, *args, **kwargs):
        if path == legacy:
            raise PermissionError("access denied")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)
    with pytest.raises(GmailError, match="Could not read processed Gmail message state"):
        GmailHistoryProcessor(
            object(), str(tmp_path / "history.json"), str(tmp_path), FakeTaskRunner(),
        )


def test_processed_ids_migration_rolls_back_partial_inserts(tmp_path):
    state = tmp_path / "history.json"
    legacy = tmp_path / "history.processed.json"
    legacy.write_text(json.dumps({"message_ids": ["first", "second"]}), encoding="utf-8")
    database = tmp_path / "history.processed.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE processed_messages (message_id TEXT PRIMARY KEY NOT NULL)")
        db.execute(
            "CREATE TRIGGER reject_second BEFORE INSERT ON processed_messages "
            "WHEN NEW.message_id = 'second' BEGIN SELECT RAISE(FAIL, 'storage failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="storage failure"):
        GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT message_id FROM processed_messages").fetchall() == []
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        db.execute("DROP TRIGGER reject_second")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    assert all(message_id in processor.processed_message_ids for message_id in ("first", "second"))


def test_backup_restores_processed_ids(monkeypatch, tmp_path):
    from buzz.backup import create_backup, restore_backup

    source = tmp_path / "source"
    source.mkdir()
    processor = GmailHistoryProcessor(
        object(), str(source / ".gmail-history.json"), str(source), FakeTaskRunner(),
    )
    monkeypatch.setattr(processor, "_transcribe_messages", lambda ids: None)
    processor.process_queued_message("processed")
    archive = tmp_path / "backup.zip"
    create_backup(source, archive)
    target = tmp_path / "target"
    restore_backup(archive, target)
    restored = GmailHistoryProcessor(
        object(), str(target / ".gmail-history.json"), str(target), FakeTaskRunner(),
    )
    assert "processed" in restored.processed_message_ids


def test_processed_ids_write_failure_leaves_message_retryable(monkeypatch, tmp_path):
    state = tmp_path / "history.json"
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    database = tmp_path / "history.processed.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TRIGGER reject_message BEFORE INSERT ON processed_messages "
            "BEGIN SELECT RAISE(FAIL, 'storage failure'); END"
        )
    transcribed = []
    monkeypatch.setattr(processor, "_transcribe_messages", lambda ids: transcribed.extend(ids))

    with pytest.raises(sqlite3.IntegrityError, match="storage failure"):
        processor.process_queued_message("message-1")
    assert "message-1" not in processor.processed_message_ids
    with sqlite3.connect(database) as db:
        db.execute("DROP TRIGGER reject_message")
    processor.process_queued_message("message-1")
    assert transcribed == ["message-1", "message-1"]
    assert "message-1" in processor.processed_message_ids


def test_reconciliation_filters_large_candidate_set_using_persisted_ids(monkeypatch, tmp_path):
    state = tmp_path / "history.json"
    legacy = tmp_path / "history.processed.json"
    legacy.write_text(
        json.dumps({"message_ids": [f"old-{i}" for i in range(1100)]}), encoding="utf-8",
    )
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    monkeypatch.setattr(
        "buzz.gmail_pubsub.find_recent_voicemail_message_ids",
        lambda *args, **kwargs: {f"old-{i}" for i in range(1100)} | {"new"},
    )
    enqueued = []
    queue = SimpleNamespace(
        enqueue_resolutions=lambda ids, recovery: enqueued.append((ids, recovery)),
    )
    processor.reconcile_recent_voicemails(queue=queue)
    assert enqueued == [({"new"}, True)]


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
            GmailAttachment(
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
        gmail_message_id, model_engine=None, **kwargs: (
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
            GmailAttachment(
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
        gmail_message_id, model_engine=None, **kwargs: (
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
            GmailAttachment(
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
        gmail_message_id, model_engine=None, **kwargs: (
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
            GmailAttachment(
                path=f"{output_directory}/voicemail.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            ),
            GmailAttachment(
                path=f"{output_directory}/second.mp3",
                email_datetime=datetime.datetime(2026, 12, 11, 10, 30),
                filename="voicemail.mp3",
                message_id="message-1",
            ),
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
        gmail_message_id, model_engine=None, **kwargs: (
            file_path,
            email_datetime,
            filename,
            output_directory,
            model_size,
            prompt,
            gmail_message_id,
        ),
    )
    old = tmp_path / "voicemail.txt"
    old.write_text("Gmail message ID: message-1\n\nTranscript:\nold", encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("Gmail message ID: message-2\n\nTranscript:\nother", encoding="utf-8")
    staged = tmp_path / ".buzz-gmail-reprocess-interrupted" / "incomplete.txt"
    staged.parent.mkdir()
    staged.write_text("Gmail message ID: message-1\n\nTranscript:\npartial", encoding="utf-8")

    def run(tasks):
        runner.tasks.extend(tasks)
        assert old.exists()
        for index, task in enumerate(tasks):
            (Path(task[3]) / old.name).write_text(
                f"Gmail message ID: message-1\n\nTranscript:\nnew {index}",
                encoding="utf-8",
            )

    monkeypatch.setattr(runner, "run", run)

    processor.reprocess_message_id("message-1")

    assert len(runner.tasks) == 2
    assert not old.exists()
    assert other.exists()
    assert staged.exists()
    replacement = tmp_path / "voicemail (1).txt"
    assert replacement.read_text(encoding="utf-8").endswith("new 0")
    assert (tmp_path / "voicemail (2).txt").read_text(encoding="utf-8").endswith("new 1")


def test_reprocess_exact_message_preserves_processed_state_on_failure(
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
        lambda message_ids, directory: (_ for _ in ()).throw(
            RuntimeError("transcription failed")
        ),
    )

    try:
        processor.reprocess_message_id("message-1")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Expected RuntimeError")

    assert "message-1" in processor.processed_message_ids


def test_reprocess_failure_or_missing_audio_preserves_old_transcript(monkeypatch, tmp_path):
    old = tmp_path / "old.txt"
    old.write_text("Gmail message ID: message-1\n\nTranscript:\nold", encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(tmp_path / "history.json"), str(tmp_path),
                                      FakeTaskRunner())

    def fail(message_ids, directory):
        (Path(directory) / "partial.txt").write_text("partial", encoding="utf-8")
        raise RuntimeError("transcription failed")

    monkeypatch.setattr(processor, "_transcribe_messages", fail)
    with pytest.raises(RuntimeError, match="transcription failed"):
        processor.reprocess_message_id("message-1")
    assert old.read_text(encoding="utf-8").endswith("old")

    monkeypatch.setattr(processor, "_transcribe_messages", lambda ids, directory: [])
    with pytest.raises(GmailError, match="no audio attachments"):
        processor.reprocess_message_id("message-1")
    assert old.read_text(encoding="utf-8").endswith("old")


def test_reprocess_preserves_old_transcript_if_publication_fails(monkeypatch, tmp_path):
    old = tmp_path / "old.txt"
    old.write_text("Gmail message ID: message-1\n\nTranscript:\nold", encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(tmp_path / "history.json"), str(tmp_path),
                                      FakeTaskRunner())

    def transcribe(message_ids, directory):
        path = Path(directory) / "new.txt"
        path.write_text("Gmail message ID: message-1\n\nTranscript:\nnew", encoding="utf-8")
        return [path]

    monkeypatch.setattr(processor, "_transcribe_messages", transcribe)
    monkeypatch.setattr(
        "buzz.gmail_pubsub.shutil.copyfileobj",
        lambda src, dst: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        processor.reprocess_message_id("message-1")
    assert old.read_text(encoding="utf-8").endswith("old")
    assert not (tmp_path / "new.txt").exists()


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


def test_pubsub_receipt_records_notification_and_survives_watch_updates(monkeypatch, tmp_path):
    from buzz.service_supervisor import _watch_status

    status_path = tmp_path / "watch.json"
    status = GmailWatchStatus(str(status_path))
    status.report("registered", expiration="9999999999999")
    subscriber = FakeSubscriber()
    message = FakeMessage()
    clock = [1760000000]
    monkeypatch.setattr("buzz.gmail_pubsub.time.time", lambda: clock[0])

    listen_to_gmail_pubsub(
        subscriber, "projects/test/subscriptions/buzz",
        SimpleNamespace(process_history_id=lambda history_id: None), watch_status=status,
    )
    subscriber.callback(message)

    assert message.acked
    data = json.loads(status_path.read_text(encoding="utf-8"))
    assert data == {
        "state": "registered", "error_type": "", "expiration": "9999999999999",
        "last_notification": 1760000000,
    }
    local_time = datetime.datetime.fromtimestamp(1760000000).strftime("%Y-%m-%d %H:%M:%S")
    assert _watch_status(status_path, True, 5) == (
        f"Registered; last notification: {local_time} (local)", False
    )

    status.report("renewal_failed", error=GmailError("private details"))
    assert json.loads(status_path.read_text(encoding="utf-8")) == {
        "state": "renewal_failed", "error_type": "GmailError", "expiration": None,
        "last_notification": 1760000000,
    }
    status.report("registered", expiration="9999999999999")
    assert json.loads(status_path.read_text(encoding="utf-8"))["last_notification"] == 1760000000
    clock[0] += 60
    subscriber.callback(FakeMessage())
    assert json.loads(status_path.read_text(encoding="utf-8"))["last_notification"] == 1760000060


def test_pubsub_invalid_notification_does_not_confirm_delivery(tmp_path):
    status_path = tmp_path / "watch.json"
    status = GmailWatchStatus(str(status_path))
    status.report("registered")
    subscriber = FakeSubscriber()
    message = FakeMessage()
    message.data = b"{}"
    listen_to_gmail_pubsub(
        subscriber, "projects/test/subscriptions/buzz",
        SimpleNamespace(process_history_id=lambda history_id: None), watch_status=status,
    )

    with pytest.raises(GmailError, match="no historyId"):
        subscriber.callback(message)

    assert message.nacked and not message.acked
    assert "last_notification" not in json.loads(status_path.read_text(encoding="utf-8"))


def test_pubsub_receipt_is_recorded_even_if_enqueue_fails(monkeypatch, tmp_path):
    status_path = tmp_path / "watch.json"
    status = GmailWatchStatus(str(status_path))
    status.report("registered")
    subscriber = FakeSubscriber()
    message = FakeMessage()
    queue = SimpleNamespace(
        enqueue=lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk"))
    )
    monkeypatch.setattr("buzz.gmail_pubsub.time.time", lambda: 1760000000)
    listen_to_gmail_pubsub(
        subscriber, "projects/test/subscriptions/buzz", object(), queue, watch_status=status,
    )

    with pytest.raises(sqlite3.OperationalError, match="disk"):
        subscriber.callback(message)

    assert message.nacked and not message.acked
    assert json.loads(status_path.read_text(encoding="utf-8"))["last_notification"] == 1760000000


def test_status_write_failure_does_not_block_pubsub_delivery(monkeypatch, tmp_path, caplog):
    status = GmailWatchStatus(str(tmp_path / "watch.json"))
    status.report("registered")
    subscriber = FakeSubscriber()
    message = FakeMessage()
    listen_to_gmail_pubsub(
        subscriber, "projects/test/subscriptions/buzz",
        SimpleNamespace(process_history_id=lambda history_id: None), watch_status=status,
    )
    monkeypatch.setattr(
        GmailHistoryProcessor, "_atomic_write_json",
        lambda *args: (_ for _ in ()).throw(OSError("disk unavailable")),
    )

    subscriber.callback(message)

    assert message.acked and not message.nacked
    assert "Could not report Gmail watch status" in caplog.text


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


def test_pubsub_acknowledges_only_after_durable_enqueue(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    subscriber = FakeSubscriber()
    message = FakeMessage()
    listen_to_gmail_pubsub(
        subscriber, "projects/test/subscriptions/buzz", object(), queue
    )
    subscriber.callback(message)
    assert message.acked
    assert queue.claim(10**12)[:3] == ("history:101", "history", "101")


def test_reprocess_does_not_remove_transcript_edited_during_processing(monkeypatch, tmp_path):
    old = tmp_path / "old.txt"
    old.write_text("Gmail message ID: message-1\n\nTranscript:\nold", encoding="utf-8")
    processor = GmailHistoryProcessor(
        object(), str(tmp_path / "history.json"), str(tmp_path), FakeTaskRunner(),
    )

    def transcribe(message_ids, directory):
        old.write_text("Gmail message ID: message-1\n\nTranscript:\nedited", encoding="utf-8")
        path = Path(directory) / "new.txt"
        path.write_text("Gmail message ID: message-1\n\nTranscript:\nnew", encoding="utf-8")
        return [path]

    monkeypatch.setattr(processor, "_transcribe_messages", transcribe)
    with pytest.raises(GmailError, match="changed during reprocessing"):
        processor.reprocess_message_id("message-1")
    assert old.read_text(encoding="utf-8").endswith("edited")
    assert (tmp_path / "new.txt").read_text(encoding="utf-8").endswith("new")


def test_pubsub_nacks_when_job_cannot_be_persisted():
    subscriber = FakeSubscriber()
    queue = SimpleNamespace(
        enqueue=lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk"))
    )
    message = FakeMessage()
    listen_to_gmail_pubsub(
        subscriber, "projects/test/subscriptions/buzz", object(), queue
    )
    try:
        subscriber.callback(message)
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("Expected storage failure")
    assert message.nacked and not message.acked


def test_job_queue_recovers_running_jobs_and_retries_failures(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    queue = GmailJobQueue(path)
    queue.enqueue("history", "101", "history:101")
    assert queue.claim(10**12) is not None

    queue = GmailJobQueue(path)
    stop = threading.Event()
    calls = []

    def fail(value, queue):
        calls.append(value)
        stop.set()
        raise RuntimeError("temporary failure")

    worker = threading.Thread(
        target=run_gmail_jobs,
        args=(queue, SimpleNamespace(process_history_id=fail), stop),
    )
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert calls == ["101"]
    with sqlite3.connect(path) as db:
        status, attempts, retry_at, error = db.execute(
            "SELECT status, attempts, retry_at, last_error FROM jobs"
        ).fetchone()
    assert (status, attempts, retry_at, error) == ("failed", 1, 0, "temporary failure")
    assert queue.claim(10**12) is None
    queue = GmailJobQueue(path)
    job = queue.claim(10**12)
    assert job[:3] == ("history:101", "history", "101")
    queue.complete(job[0], 10**12)
    assert queue.claim(10**12) is None


def test_new_gmail_notification_requeues_failed_jobs(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("message", "old", "message:old")
    job = queue.claim(10**12)
    queue.fail(job[0], 1, "temporary failure", 10)
    assert queue.claim(10**12) is None
    queue.enqueue("reprocess", "other", "other")
    assert queue.claim(10**12)[:3] == ("other", "reprocess", "other")
    assert queue.claim(10**12) is None

    subscriber = FakeSubscriber()
    message = FakeMessage()
    listen_to_gmail_pubsub(subscriber, "projects/test/subscriptions/buzz", object(), queue)
    subscriber.callback(message)
    assert message.acked
    jobs = {queue.claim(10**12)[:3], queue.claim(10**12)[:3]}
    assert jobs == {("message:old", "message", "old"), ("history:101", "history", "101")}


def test_restart_requeues_legacy_delayed_failures(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("message", "old", "message:old")
    with sqlite3.connect(queue.path) as db:
        db.execute(
            "UPDATE jobs SET attempts = 1, retry_at = ?, last_error = 'old failure'",
            (10**12,),
        )
    assert queue.claim(10**12 - 1) is None
    recovered = GmailJobQueue(queue.path)
    assert recovered.claim(time.time())[:3] == ("message:old", "message", "old")


def test_failed_job_wakes_and_retries_after_gmail_notification(tmp_path, monkeypatch):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    stop = threading.Event()
    failed = threading.Event()
    processed = threading.Event()
    attempts = []
    original_fail = queue.fail

    def fail(*args):
        original_fail(*args)
        failed.set()

    def process(value):
        attempts.append(value)
        if len(attempts) == 1:
            raise RuntimeError("temporary failure")
        processed.set()
        stop.set()

    monkeypatch.setattr(queue, "fail", fail)
    processor = SimpleNamespace(
        process_queued_message=process, process_history_id=lambda *args: None,
    )
    worker = threading.Thread(target=run_gmail_jobs, args=(queue, processor, stop))
    worker.start()
    try:
        queue.enqueue("message", "old", "message:old")
        assert failed.wait(5)
        assert not processed.wait(0.2)
        subscriber = FakeSubscriber()
        message = FakeMessage()
        listen_to_gmail_pubsub(subscriber, "projects/test/subscriptions/buzz", object(), queue)
        subscriber.callback(message)
        assert message.acked
        assert processed.wait(2)
        assert attempts == ["old", "old"]
    finally:
        stop.set()
        queue.wake()
        worker.join(timeout=5)
    assert not worker.is_alive()


def test_idle_worker_wakes_immediately_when_work_is_enqueued(tmp_path, monkeypatch):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    stop = threading.Event()
    idle = threading.Event()
    processed = threading.Event()
    original_claim = queue.claim

    def claim(*args, **kwargs):
        job = original_claim(*args, **kwargs)
        if job is None:
            idle.set()
        return job

    def process(value):
        assert value == "new"
        processed.set()
        stop.set()

    monkeypatch.setattr(queue, "claim", claim)
    worker = threading.Thread(
        target=run_gmail_jobs,
        args=(queue, SimpleNamespace(process_queued_message=process), stop),
    )
    worker.start()
    try:
        assert idle.wait(5)
        queue.enqueue("message", "new")
        assert processed.wait(1)
    finally:
        stop.set()
        queue.wake()
        worker.join(timeout=5)
    assert not worker.is_alive()


def test_idle_resource_checks_do_not_poll_queue(tmp_path, monkeypatch):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    stop = threading.Event()
    checks = []
    claims = []
    original_claim = queue.claim

    def claim(*args, **kwargs):
        claims.append(1)
        return original_claim(*args, **kwargs)

    def check_resources():
        checks.append(1)
        if len(checks) == 2:
            stop.set()

    monkeypatch.setattr(queue, "claim", claim)
    run_gmail_jobs(queue, object(), stop, idle_callback=check_resources)
    assert len(claims) == 1
    assert len(checks) == 2


def test_job_queue_checks_idle_resources_between_jobs(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("message", "first")
    queue.enqueue("message", "second")
    stop = threading.Event()
    events = []

    def process(value):
        events.append(value)
        if value == "second":
            stop.set()

    run_gmail_jobs(
        queue, SimpleNamespace(process_queued_message=process), stop,
        idle_callback=lambda: events.append("idle check"),
    )

    assert events == ["idle check", "first", "idle check", "second"]


def test_quota_error_delays_other_queued_gmail_jobs(monkeypatch, tmp_path):
    clock = [0.0]

    class LimiterEvent:
        def is_set(self):
            return False

        def wait(self, delay):
            clock[0] += delay
            return False

    monkeypatch.setattr("buzz.gmail.time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr("buzz.gmail.random.uniform", lambda low, high: 0)
    limiter = GmailRequestLimiter(LimiterEvent())
    request = _RateLimitedRequest(object(), None, "https://example.invalid", limiter=limiter)
    error = HttpError(
        Response({"status": "403"}),
        b'{"error":{"message":"quota","errors":[{"reason":"rateLimitExceeded"}]}}',
    )
    calls = []

    def execute(*args, **kwargs):
        calls.append(clock[0])
        if len(calls) == 1:
            raise error
        return {}

    monkeypatch.setattr(HttpRequest, "execute", execute)
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("message", "first", "first")
    queue.enqueue("message", "second", "second")
    stop = threading.Event()

    def process(value):
        try:
            request.execute()
        except HttpError as exc:
            raise GmailError(f"Gmail rateLimitExceeded: {exc}") from exc
        stop.set()

    run_gmail_jobs(queue, SimpleNamespace(process_queued_message=process), stop)
    assert calls == [0, 60]
    with sqlite3.connect(queue.path) as db:
        assert db.execute("SELECT id, status FROM jobs ORDER BY id").fetchall() == [
            ("first", "failed"), ("second", "completed"),
        ]


def test_reprocess_request_is_durable_before_removal(tmp_path):
    directory = tmp_path / "requests"
    directory.mkdir()
    request = directory / "request.json"
    request.write_text(json.dumps({"message_id": "message-1"}), encoding="utf-8")
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    process_reprocess_requests(object(), directory, queue)
    assert not request.exists()
    assert queue.claim(10**12)[:3] == ("request:request", "reprocess", "message-1")


def test_reprocess_watcher_recovers_and_processes_atomic_requests_without_polling(
    monkeypatch, tmp_path,
):
    directory = tmp_path / "requests"
    directory.mkdir()
    existing = directory / "existing.json"
    existing.write_text(json.dumps({"message_id": "old"}), encoding="utf-8")
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    scans = []
    scanned = threading.Event()

    def scan(*args):
        scans.append(1)
        process_reprocess_requests(*args)
        scanned.set()

    monkeypatch.setattr("buzz.gmail_pubsub.process_reprocess_requests", scan)
    observer = watch_reprocess_requests(object(), directory, queue)
    try:
        assert not existing.exists()
        assert queue.claim(10**12)[:3] == ("request:existing", "reprocess", "old")
        scanned.clear()
        assert not scanned.wait(2.2)
        assert len(scans) == 1

        temporary = directory / "new.tmp"
        temporary.write_text(json.dumps({"message_id": "new"}), encoding="utf-8")
        temporary.replace(directory / "new.json")
        assert scanned.wait(1.5)
        assert queue.claim(10**12)[:3] == ("request:new", "reprocess", "new")
        assert not (directory / "new.json").exists()
    finally:
        observer.stop()
        observer.join()
    assert not observer.is_alive()


def test_reprocess_watcher_observes_requests_arriving_during_startup(monkeypatch, tmp_path):
    directory = tmp_path / "requests"
    directory.mkdir()
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    initial_scan = threading.Event()
    finish_startup = threading.Event()
    subsequent_scan = threading.Event()
    scans = []
    observers = []

    def scan(*args):
        scans.append(1)
        process_reprocess_requests(*args)
        if len(scans) == 1:
            initial_scan.set()
            assert finish_startup.wait(5)
        else:
            subsequent_scan.set()

    monkeypatch.setattr("buzz.gmail_pubsub.process_reprocess_requests", scan)
    starter = threading.Thread(
        target=lambda: observers.append(watch_reprocess_requests(object(), directory, queue))
    )
    starter.start()
    try:
        assert initial_scan.wait(5)
        temporary = directory / "new.tmp"
        temporary.write_text(json.dumps({"message_id": "new"}), encoding="utf-8")
        temporary.replace(directory / "new.json")
        finish_startup.set()
        starter.join(5)
        assert not starter.is_alive()
        assert subsequent_scan.wait(5)
        assert queue.claim(10**12)[:3] == ("request:new", "reprocess", "new")
    finally:
        finish_startup.set()
        starter.join()
        for observer in observers:
            observer.stop()
            observer.join()


def test_reprocess_watcher_cleans_up_and_reports_startup_failure(monkeypatch, tmp_path):
    stopped = []
    observer = SimpleNamespace(
        schedule=lambda *args, **kwargs: None,
        start=lambda: (_ for _ in ()).throw(OSError("watch failed")),
        stop=lambda: stopped.append(True),
        is_alive=lambda: False,
    )
    monkeypatch.setattr("buzz.gmail_pubsub.Observer", lambda: observer)

    with pytest.raises(OSError, match="watch failed"):
        watch_reprocess_requests(object(), tmp_path / "requests", object())
    assert stopped == [True]


def test_reprocess_watcher_retains_failed_request_until_another_file_event(
    monkeypatch, tmp_path, caplog,
):
    directory = tmp_path / "requests"
    directory.mkdir()
    request = directory / "failed.json"
    request.write_text(json.dumps({"message_id": "old"}), encoding="utf-8")
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    enqueue = queue.enqueue
    monkeypatch.setattr(
        queue, "enqueue",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("disk")),
    )
    observer = watch_reprocess_requests(object(), directory, queue)
    try:
        assert request.exists()
        assert "Could not process Gmail reprocess request" in caplog.text
        processed = threading.Event()

        def enqueue_and_signal(*args, **kwargs):
            enqueue(*args, **kwargs)
            if args[1] == "new":
                processed.set()

        monkeypatch.setattr(queue, "enqueue", enqueue_and_signal)
        temporary = directory / "new.tmp"
        temporary.write_text(json.dumps({"message_id": "new"}), encoding="utf-8")
        temporary.replace(directory / "new.json")
        assert processed.wait(3)
        assert queue.claim(10**12)[:3] == ("request:failed", "reprocess", "old")
        assert queue.claim(10**12)[:3] == ("request:new", "reprocess", "new")
    finally:
        observer.stop()
        observer.join()


@pytest.mark.parametrize("observer_alive,emitter_alive", [(False, True), (True, False)])
def test_pubsub_listener_reports_stopped_reprocess_watcher(observer_alive, emitter_alive):
    cancelled = []
    future = SimpleNamespace(cancel=lambda: cancelled.append(True))
    subscriber = SimpleNamespace(subscribe=lambda *args, **kwargs: future)
    worker = SimpleNamespace(is_alive=lambda: True)
    observer = SimpleNamespace(
        is_alive=lambda: observer_alive,
        emitters=[SimpleNamespace(is_alive=lambda: emitter_alive)],
    )

    with pytest.raises(RuntimeError, match="reprocess request watcher stopped"):
        listen_to_gmail_pubsub(
            subscriber, "subscription", object(), worker=worker, request_observer=observer,
        )
    assert cancelled == [True]


def test_older_history_job_does_not_move_checkpoint_backwards(tmp_path, monkeypatch):
    state = tmp_path / "history.json"
    state.write_text(json.dumps({"history_id": "102"}), encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda *args: (_ for _ in ()).throw(AssertionError("should not fetch old history")),
    )
    processor.process_history_id("101")
    assert json.loads(state.read_text(encoding="utf-8"))["history_id"] == "102"


def test_history_persists_message_jobs_before_advancing_checkpoint(tmp_path, monkeypatch):
    state = tmp_path / "history.json"
    state.write_text(json.dumps({"history_id": "100"}), encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda *args: [{"messagesAdded": [{"message": {"id": "message-1"}}]}],
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda service, ids: ids,
    )
    processor.process_history_id("101", queue)
    assert json.loads(state.read_text(encoding="utf-8"))["history_id"] == "101"
    recovered = GmailJobQueue(tmp_path / "jobs.sqlite3")
    assert recovered.claim(10**12)[:3] == ("resolve:message-1", "resolve", "message-1")


def test_history_does_not_advance_if_message_enqueue_fails(tmp_path, monkeypatch):
    state = tmp_path / "history.json"
    state.write_text(json.dumps({"history_id": "100"}), encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda *args: [{"messagesAdded": [{"message": {"id": "message-1"}}]}],
    )
    monkeypatch.setattr("buzz.gmail_pubsub.resolve_latest_message_ids", lambda _, ids: ids)
    queue = SimpleNamespace(
        enqueue_resolutions=lambda *args, **kwargs: (
            _ for _ in ()
        ).throw(sqlite3.OperationalError("disk"))
    )
    try:
        processor.process_history_id("101", queue)
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("Expected storage failure")
    assert json.loads(state.read_text(encoding="utf-8"))["history_id"] == "100"


def test_worker_expands_and_completes_message_job(tmp_path, monkeypatch):
    state = tmp_path / "history.json"
    state.write_text(json.dumps({"history_id": "100"}), encoding="utf-8")
    processor = GmailHistoryProcessor(object(), str(state), str(tmp_path), FakeTaskRunner())
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("history", "101", "history:101")
    monkeypatch.setattr(
        "buzz.gmail_pubsub.list_gmail_history",
        lambda *args: [{"messagesAdded": [{"message": {"id": "message-1"}}]}],
    )
    monkeypatch.setattr("buzz.gmail_pubsub.resolve_latest_message_ids", lambda _, ids: ids)
    transcribed = []
    monkeypatch.setattr(processor, "_transcribe_messages", lambda ids: transcribed.extend(ids))
    stop = threading.Event()
    process_message = processor.process_queued_message

    def finish(message_id):
        process_message(message_id)
        stop.set()

    monkeypatch.setattr(processor, "process_queued_message", finish)
    worker = threading.Thread(target=run_gmail_jobs, args=(queue, processor, stop))
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert transcribed == ["message-1"]
    with sqlite3.connect(queue.path) as db:
        jobs = db.execute("SELECT kind, status FROM jobs ORDER BY kind").fetchall()
    assert jobs == [
        ("history", "completed"), ("new_message", "completed"), ("resolve", "completed"),
    ]
    assert "message-1" in processor.processed_message_ids


def test_reconciliation_saves_small_resolution_jobs_without_bulk_resolution(
    tmp_path, monkeypatch
):
    processor = GmailHistoryProcessor(
        object(), str(tmp_path / "history.json"), str(tmp_path), FakeTaskRunner()
    )
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(
        "buzz.gmail_pubsub.find_recent_voicemail_message_ids",
        lambda *args, **kwargs: {"old-1", "old-2"},
    )
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids",
        lambda *args: (_ for _ in ()).throw(AssertionError("bulk resolution")),
    )
    processor.reconcile_recent_voicemails(queue=queue)
    recovered = GmailJobQueue(queue.path)
    with sqlite3.connect(recovered.path) as db:
        jobs = db.execute("SELECT kind, value, status FROM jobs ORDER BY value").fetchall()
    assert jobs == [("recovery", "old-1", "pending"), ("recovery", "old-2", "pending")]


def test_resolution_enqueues_latest_thread_message_and_is_durable(tmp_path, monkeypatch):
    processor = GmailHistoryProcessor(
        object(), str(tmp_path / "history.json"), str(tmp_path), FakeTaskRunner()
    )
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    resolved = []

    def resolve(service, ids):
        resolved.append(ids)
        return {"latest"}

    monkeypatch.setattr("buzz.gmail_pubsub.resolve_latest_message_ids", resolve)
    processor.process_queued_resolution("old-1", queue)
    processor.process_queued_resolution("old-2", queue)
    assert resolved == [{"old-1"}, {"old-2"}]
    recovered = GmailJobQueue(queue.path)
    assert recovered.claim(10**12)[:3] == ("message:latest", "new_message", "latest")
    assert recovered.claim(10**12) is None


def test_queue_prioritizes_new_work_and_guarantees_recovery_progress(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("history", "0", "history:0")
    queue.enqueue("message", "waiting", "message:waiting")
    queue.enqueue("recovery", "older", "recovery:older")
    stop = threading.Event()
    events = []

    class Processor:
        def process_history_id(self, value, queue):
            events.append("history")
            queue.enqueue("history", str(int(value) + 1), f"history:{int(value) + 1}")
            if len(events) >= 8:
                stop.set()

        def process_queued_message(self, value):
            events.append("message")

        def process_queued_resolution(self, value, queue, recovery=False):
            events.append("recovery")

    run_gmail_jobs(queue, Processor(), stop)
    assert events[0] == "history"
    assert "recovery" in events[:7]
    assert "message" in events[:8]


def test_reconciliation_enqueue_coalesces_only_outstanding_scans(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue_reconciliation()
    queue.enqueue_reconciliation()
    with sqlite3.connect(queue.path) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    job = queue.claim(10**12)
    queue.complete(job[0], 10**12)
    queue.enqueue_reconciliation()
    with sqlite3.connect(queue.path) as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2


def test_new_message_outranks_old_backlog_and_upgrades_pending_job(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue_messages({"old", "new"})
    queue.enqueue_messages({"new"}, urgent=True)
    assert queue.claim(10**12)[:3] == ("message:new", "new_message", "new")
    assert queue.claim(10**12)[:3] == ("message:old", "message", "old")


def test_recovery_coalesces_pending_candidates_but_revisits_completed(tmp_path, monkeypatch):
    processor = GmailHistoryProcessor(
        object(), str(tmp_path / "history.json"), str(tmp_path), FakeTaskRunner()
    )
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    latest = {"first"}
    monkeypatch.setattr("buzz.gmail_pubsub.resolve_latest_message_ids", lambda *_: latest)
    queue.enqueue_resolutions({"candidate"}, recovery=True)
    queue.enqueue_resolutions({"candidate"}, recovery=True)
    job = queue.claim(10**12)
    processor.process_queued_resolution(job[2], queue, recovery=True)
    queue.complete(job[0], 10**12)
    latest.clear()
    latest.add("second")
    queue.enqueue_resolutions({"candidate"}, recovery=True)
    job = queue.claim(10**12, preferred=("recovery",))
    assert job[:3] == ("recovery:candidate", "recovery", "candidate")
    processor.process_queued_resolution(job[2], queue, recovery=True)
    with sqlite3.connect(queue.path) as db:
        messages = db.execute(
            "SELECT value FROM jobs WHERE kind = 'message' ORDER BY value"
        ).fetchall()
    assert messages == [("first",), ("second",)]


def test_resolution_failure_retries_without_losing_candidate(tmp_path, monkeypatch):
    processor = GmailHistoryProcessor(
        object(), str(tmp_path / "history.json"), str(tmp_path), FakeTaskRunner()
    )
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue_resolutions({"candidate"}, recovery=True)
    stop = threading.Event()

    def fail(*args):
        stop.set()
        raise GmailError("temporary failure")

    monkeypatch.setattr("buzz.gmail_pubsub.resolve_latest_message_ids", fail)
    run_gmail_jobs(queue, processor, stop)
    with sqlite3.connect(queue.path) as db:
        status, attempts, retry_at = db.execute(
            "SELECT status, attempts, retry_at FROM jobs WHERE id = 'recovery:candidate'"
        ).fetchone()
    assert (status, attempts, retry_at) == ("failed", 1, 0)
    monkeypatch.setattr(
        "buzz.gmail_pubsub.resolve_latest_message_ids", lambda *_: {"latest"}
    )
    assert queue.claim(10**12) is None
    queue = GmailJobQueue(queue.path)
    job = queue.claim(10**12)
    processor.process_queued_resolution(job[2], queue, recovery=True)
    queue.complete(job[0], 10**12)
    assert queue.claim(10**12)[:3] == ("message:latest", "message", "latest")


def test_new_resolution_and_message_progress_under_continuous_history(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue("history", "0", "history:0")
    queue.enqueue_resolutions({"candidate"})
    stop = threading.Event()
    events = []

    class Processor:
        def process_history_id(self, value, queue):
            events.append("history")
            queue.enqueue("history", str(int(value) + 1), f"history:{int(value) + 1}")
            if len(events) >= 20:
                stop.set()

        def process_queued_resolution(self, value, queue, recovery=False):
            events.append("resolve")
            queue.enqueue_messages({"new"}, urgent=True)

        def process_queued_message(self, value):
            events.append("new_message")
            stop.set()

    run_gmail_jobs(queue, Processor(), stop)
    assert events[0] == "history"
    assert "resolve" in events
    assert "new_message" in events
    assert events.index("resolve") <= 5
    assert events.index("new_message") <= 7


def test_recovery_and_old_transcriptions_progress_under_continuous_new_messages(tmp_path):
    queue = GmailJobQueue(tmp_path / "jobs.sqlite3")
    queue.enqueue_messages({"new-0"}, urgent=True)
    queue.enqueue_messages({"old"})
    queue.enqueue_resolutions({"candidate"}, recovery=True)
    stop = threading.Event()
    events = []

    class Processor:
        def process_queued_message(self, value):
            events.append(value)
            if value.startswith("new-"):
                queue.enqueue_messages({f"new-{len(events)}"}, urgent=True)
            if len(events) >= 10:
                stop.set()

        def process_queued_resolution(self, value, queue, recovery=False):
            events.append("recovery")

    run_gmail_jobs(queue, Processor(), stop)
    assert events[0] == "new-0"
    assert "recovery" in events[:7]
    assert "old" in events[:8]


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
