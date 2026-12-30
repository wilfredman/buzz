import argparse
import datetime
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import closing
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QLockFile
from google.cloud import pubsub_v1
from google.api_core.exceptions import AlreadyExists
from google.api_core.exceptions import GoogleAPICallError
from platformdirs import user_data_dir
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from buzz.gmail import (
    GmailError,
    GmailHistoryExpired,
    GmailRequestLimiter,
    create_gmail_service,
    download_message_attachments,
    find_recent_voicemail_message_ids,
    load_pubsub_service_account_credentials,
    list_gmail_history,
    is_gmail_rate_limit_error,
    resolve_latest_message_ids,
    start_gmail_watch,
)
from buzz.headless import HeadlessTaskRunner
from buzz.headless import cleanup_interrupted_transcription
from buzz.gmail_engine import GmailEngine
from buzz.gmail_job_queue import GmailJobQueue, run_gmail_jobs
from buzz.gmail_transcriber import GmailTranscriptionRunner, gmail_model_type
from buzz.model_loader import (
    ModelDownloader,
    TranscriptionModel,
    WhisperModelSize,
)
from buzz.transcript_text import REPROCESS_STAGING_PREFIX, parse_transcript_text, transcript_paths
from buzz.transcriber.transcriber import (
    FileTranscriptionOptions,
    FileTranscriptionTask,
    OutputFormat,
    Task,
    TranscriptionOptions,
)


class _ProcessedMessageIds:
    def __init__(self, state_file: Path) -> None:
        self.path = state_file.with_name(f"{state_file.stem}.processed.sqlite3")
        legacy = state_file.with_name(f"{state_file.stem}.processed.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS processed_messages "
                    "(message_id TEXT PRIMARY KEY NOT NULL)"
                )
                try:
                    try:
                        legacy_data = legacy.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        legacy_data = None
                    if legacy_data is not None:
                        data = json.loads(legacy_data)
                        if not isinstance(data, dict):
                            raise ValueError("expected an object")
                        ids = data.get("message_ids")
                        if not isinstance(ids, list) or not all(
                            isinstance(item, str) for item in ids
                        ):
                            raise ValueError("message_ids must be a list of strings")
                        db.executemany(
                            "INSERT OR IGNORE INTO processed_messages (message_id) VALUES (?)",
                            ((message_id,) for message_id in ids),
                        )
                except OSError as exc:
                    raise GmailError(
                        f"Could not read processed Gmail message state: {exc}"
                    ) from exc
                except ValueError as exc:
                    raise GmailError(f"Invalid processed Gmail message state: {exc}") from exc
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise GmailError(f"Unsupported processed Gmail message database version: {version}")
            else:
                db.execute("SELECT message_id FROM processed_messages LIMIT 0")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def __contains__(self, message_id: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?", (message_id,)
            ).fetchone() is not None

    def unprocessed(self, message_ids: set[str]) -> set[str]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            return {
                message_id for message_id in message_ids
                if db.execute(
                    "SELECT 1 FROM processed_messages WHERE message_id = ?", (message_id,)
                ).fetchone() is None
            }

    def add(self, message_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO processed_messages (message_id) VALUES (?)",
                (message_id,),
            )


class GmailHistoryProcessor:
    def __init__(
        self,
        service: Any,
        state_file: str,
        output_directory: str,
        task_runner: HeadlessTaskRunner,
        model_size: WhisperModelSize = WhisperModelSize.SMALL,
        prompt: str = "",
        model_engine: GmailEngine = GmailEngine.WHISPER,
    ) -> None:
        self.service = service
        self.state_file = Path(state_file)
        self.output_directory = output_directory
        self.task_runner = task_runner
        self.model_size = model_size
        self.prompt = prompt
        self.model_engine = model_engine
        self.processed_message_ids = _ProcessedMessageIds(self.state_file)
        self._lock = threading.Lock()
        self.stop_event = threading.Event()

    def initialize(self, history_id: str) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.state_file.exists():
            self._write_history_id(history_id)

    def reconcile_recent_voicemails(
        self, lookback_days: int = 7, queue: GmailJobQueue | None = None
    ) -> None:
        with self._lock:
            message_ids = find_recent_voicemail_message_ids(
                self.service, lookback_days=lookback_days
            )
            new_message_ids = self.processed_message_ids.unprocessed(message_ids)
            if new_message_ids:
                self._handle_message_ids(new_message_ids, queue, recovery=True)

    def process_history_id(
        self, history_id: str, queue: GmailJobQueue | None = None
    ) -> None:
        with self._lock:
            if self.stop_event.is_set():
                raise InterruptedError("Gmail listener interrupted")
            previous_history_id = self._read_history_id()
            if not previous_history_id:
                self._write_history_id(history_id)
                return
            if (
                previous_history_id.isdecimal()
                and history_id.isdecimal()
                and int(history_id) <= int(previous_history_id)
            ):
                return

            try:
                history_records = list_gmail_history(
                    self.service, previous_history_id
                )
            except GmailHistoryExpired:
                recovered_ids = find_recent_voicemail_message_ids(self.service)
                if recovered_ids:
                    self._handle_message_ids(recovered_ids, queue, recovery=True)
                self._write_history_id(history_id)
                return
            message_ids = set()
            for record in history_records:
                for history_item in (
                    record.get("messagesAdded", [])
                    + record.get("labelsAdded", [])
                ):
                    message_id = history_item.get("message", {}).get("id")
                    if message_id:
                        message_ids.add(message_id)

            new_message_ids = self.processed_message_ids.unprocessed(message_ids)
            if new_message_ids:
                self._handle_message_ids(new_message_ids, queue)

            self._write_history_id(history_id)

    def _handle_message_ids(
        self, message_ids: set[str], queue: GmailJobQueue | None,
        recovery: bool = False,
    ) -> None:
        if queue is not None:
            queue.enqueue_resolutions(message_ids, recovery=recovery)
            return
        latest_message_ids = resolve_latest_message_ids(
            self.service, message_ids
        )
        latest_message_ids = self.processed_message_ids.unprocessed(latest_message_ids)
        for message_id in sorted(latest_message_ids):
            self._process_message(message_id)

    def process_queued_resolution(
        self, message_id: str, queue: GmailJobQueue, recovery: bool = False,
    ) -> None:
        with self._lock:
            latest_message_ids = resolve_latest_message_ids(self.service, {message_id})
            queue.enqueue_messages(
                self.processed_message_ids.unprocessed(latest_message_ids), urgent=not recovery
            )

    def _process_message(self, message_id: str) -> None:
        if message_id in self.processed_message_ids:
            return
        self._transcribe_messages({message_id})
        self.processed_message_ids.add(message_id)

    def process_queued_message(self, message_id: str) -> None:
        with self._lock:
            self._process_message(message_id)

    def reprocess_message_id(self, message_id: str) -> None:
        with self._lock:
            previous = self._find_message_transcripts(message_id)
            with tempfile.TemporaryDirectory(
                prefix=REPROCESS_STAGING_PREFIX, dir=self.output_directory,
            ) as directory:
                replacements = self._transcribe_messages({message_id}, directory)
                if not replacements:
                    raise GmailError("Gmail message has no audio attachments to reprocess")
                self._publish_reprocessed_transcripts(replacements, previous)
            self.processed_message_ids.add(message_id)

    @staticmethod
    def _transcript_signature(path: Path) -> tuple[int, int, int, int, int]:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _find_message_transcripts(self, message_id: str) -> dict[Path, tuple[int, ...]]:
        previous = {}
        for path in transcript_paths(Path(self.output_directory)):
            if not path.is_file():
                continue
            before = self._transcript_signature(path)
            metadata, _ = parse_transcript_text(path.read_text(encoding="utf-8"))
            after = self._transcript_signature(path)
            if before != after:
                raise GmailError(f"Transcript changed while being read: {path}")
            if metadata.get("Gmail message ID") == message_id:
                previous[path] = after
        return previous

    def _publish_reprocessed_transcripts(
        self, replacements: list[Path], previous: dict[Path, tuple[int, ...]],
    ) -> None:
        published = []
        try:
            for source in replacements:
                destination = Path(self.output_directory) / source.name
                counter = 0
                while True:
                    try:
                        target = destination.open("xb")
                        break
                    except FileExistsError:
                        counter += 1
                        destination = Path(self.output_directory) / (
                            f"{source.stem} ({counter}){source.suffix}"
                        )
                published.append(destination)
                with target, source.open("rb") as src:
                    shutil.copyfileobj(src, target)
        except Exception:
            for path in published:
                path.unlink(missing_ok=True)
            raise

        for path, original in previous.items():
            if self._transcript_signature(path) != original:
                raise GmailError(f"Transcript changed during reprocessing: {path}")
        for path in previous:
            path.unlink()

    def _transcribe_messages(
        self, message_ids: set[str], staging_directory: str | None = None,
    ) -> list[Path]:
        with tempfile.TemporaryDirectory(prefix="buzz-gmail-history-") as temp_dir:
            attachments = []
            for message_id in sorted(message_ids):
                attachments.extend(
                    download_message_attachments(
                        self.service, message_id, temp_dir
                    )
                )

            if attachments:
                self.task_runner.prepare()
            output_directories = []
            for index in range(len(attachments)):
                if staging_directory is None:
                    output_directories.append(self.output_directory)
                else:
                    path = Path(staging_directory) / str(index)
                    path.mkdir()
                    output_directories.append(str(path))
            tasks = [
                create_transcription_task(
                    attachment.path,
                    attachment.email_datetime,
                    attachment.filename,
                    output_directory,
                    self.model_size,
                    self.prompt,
                    attachment.message_id,
                    model_engine=self.model_engine,
                    received_datetime=attachment.received_datetime,
                    voicemail_date=attachment.voicemail_date,
                    voicemail_time=attachment.voicemail_time,
                    voicemail_priority=attachment.voicemail_priority,
                    caller_id=attachment.caller_id,
                )
                for attachment, output_directory in zip(attachments, output_directories)
            ]
            try:
                self.task_runner.run(tasks)
            except Exception:
                if staging_directory is None:
                    for message_id in message_ids:
                        cleanup_interrupted_transcription(
                            self.output_directory,
                            message_id,
                        )
                raise
            replacements = []
            if staging_directory is not None:
                for directory in output_directories:
                    outputs = list(Path(directory).glob("*.txt"))
                    if len(outputs) != 1:
                        raise GmailError("Reprocessing did not produce exactly one transcript")
                    metadata, _ = parse_transcript_text(outputs[0].read_text(encoding="utf-8"))
                    if metadata.get("Gmail message ID") not in message_ids:
                        raise GmailError("Reprocessed transcript has an unexpected Gmail message ID")
                    replacements.append(outputs[0])
            return replacements

    def stop(self) -> None:
        self.stop_event.set()
        self.task_runner.stop()

    def _read_history_id(self) -> str | None:
        if not self.state_file.exists():
            return None
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8")).get(
                "history_id"
            )
        except OSError as exc:
            raise GmailError(f"Could not read Gmail history state: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise GmailError(f"Invalid Gmail history state: {exc}") from exc

    def _write_history_id(self, history_id: str) -> None:
        self._atomic_write_json(
            self.state_file,
            {"history_id": history_id},
        )

    @staticmethod
    def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
        temporary_path = path.with_name(f"{path.name}.tmp")
        temporary_path.write_text(
            json.dumps(data),
            encoding="utf-8",
        )
        temporary_path.replace(path)


class GmailWatchStatus:
    def __init__(self, path: str | None) -> None:
        self.path = Path(path) if path else None
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {}

    def report(
        self, state: str, error: Exception | None = None, expiration: Any = None,
    ) -> None:
        if self.path is None:
            return
        with self.lock:
            self.data.update(
                state=state,
                error_type=type(error).__name__ if error else "",
                expiration=expiration,
            )
            self._write()

    def notification_received(self) -> None:
        if self.path is None:
            return
        with self.lock:
            self.data["last_notification"] = time.time()
            if "state" in self.data:
                self._write()

    def _write(self) -> None:
        try:
            if self.path is not None:
                GmailHistoryProcessor._atomic_write_json(self.path, self.data)
        except OSError:
            logging.exception("Could not report Gmail watch status")


def create_transcription_task(
    file_path: str,
    email_datetime,
    filename: str,
    output_directory: str,
    model_size: WhisperModelSize = WhisperModelSize.SMALL,
    prompt: str = "",
    gmail_message_id: str = "",
    model_engine: GmailEngine = GmailEngine.WHISPER,
    received_datetime: datetime.datetime | None = None,
    voicemail_date: str | None = None,
    voicemail_time: str | None = None,
    voicemail_priority: str | None = None,
    caller_id: str | None = None,
) -> FileTranscriptionTask:
    model = TranscriptionModel(
        model_type=gmail_model_type(model_engine), whisper_model_size=model_size,
    )
    model_path = model.get_local_model_path()
    if model_path is None:
        ModelDownloader(model=model).run()
        model_path = model.get_local_model_path()
    if model_path is None:
        raise GmailError("Whisper model not found")

    return FileTranscriptionTask(
        file_path=file_path,
        source=FileTranscriptionTask.Source.FILE_IMPORT,
        model_path=model_path,
        transcription_options=TranscriptionOptions(
            model=model,
            task=Task.TRANSCRIBE,
            initial_prompt=prompt,
        ),
        file_transcription_options=FileTranscriptionOptions(
            file_paths=[file_path],
            output_formats={OutputFormat.TXT},
            include_txt_details=True,
            source_datetime=email_datetime,
            gmail_message_id=gmail_message_id,
            received_datetime=received_datetime,
            voicemail_date=voicemail_date,
            voicemail_time=voicemail_time,
            voicemail_priority=voicemail_priority,
            caller_id=caller_id,
        ),
        output_directory=output_directory,
        display_name=filename,
    )


def create_pubsub_subscriber_client(
    credentials_file: str | None,
) -> pubsub_v1.SubscriberClient:
    if credentials_file:
        credentials = load_pubsub_service_account_credentials(credentials_file)
        return pubsub_v1.SubscriberClient(credentials=credentials)
    return pubsub_v1.SubscriberClient()


def ensure_pubsub_topic_and_subscription(
    project_id: str,
    topic: str,
    subscription: str,
    credentials_file: str | None,
) -> None:
    credentials = (
        load_pubsub_service_account_credentials(credentials_file)
        if credentials_file
        else None
    )
    publisher = pubsub_v1.PublisherClient(credentials=credentials)
    subscriber = pubsub_v1.SubscriberClient(credentials=credentials)
    topic_path = publisher.topic_path(project_id, topic)
    subscription_path = subscriber.subscription_path(project_id, subscription)

    try:
        publisher.create_topic(request={"name": topic_path})
    except AlreadyExists:
        pass

    policy = publisher.get_iam_policy(request={"resource": topic_path})
    gmail_publisher = "serviceAccount:gmail-api-push@system.gserviceaccount.com"
    if not any(
        binding.role == "roles/pubsub.publisher"
        and gmail_publisher in binding.members
        for binding in policy.bindings
    ):
        binding = policy.bindings.add()
        binding.role = "roles/pubsub.publisher"
        binding.members.append(gmail_publisher)
        publisher.set_iam_policy(
            request={"resource": topic_path, "policy": policy}
        )

    try:
        subscriber.create_subscription(
            request={"name": subscription_path, "topic": topic_path}
        )
    except AlreadyExists:
        pass


def listen_to_gmail_pubsub(
    subscriber: pubsub_v1.SubscriberClient,
    subscription_path: str,
    processor: GmailHistoryProcessor,
    queue: GmailJobQueue | None = None,
    worker: threading.Thread | None = None,
    watch_status: GmailWatchStatus | None = None,
    request_observer: BaseObserver | None = None,
) -> None:
    def callback(message) -> None:
        try:
            notification = json.loads(message.data.decode("utf-8"))
            history_id = notification.get("historyId")
            if not history_id:
                raise GmailError("Pub/Sub notification has no historyId")
            if watch_status is not None:
                watch_status.notification_received()
            if queue is None:
                processor.process_history_id(str(history_id))
            else:
                queue.enqueue(
                    "history", str(history_id), f"history:{history_id}", retry_failed=True,
                )
            message.ack()
        except (
            GmailError,
            GoogleAPICallError,
            OSError,
            ValueError,
            json.JSONDecodeError,
            KeyError,
            RuntimeError,
            sqlite3.Error,
        ):
            logging.exception("Gmail Pub/Sub callback failed")
            message.nack()
            raise

    streaming_pull_future = subscriber.subscribe(
        subscription_path, callback=callback
    )
    try:
        if worker is None:
            streaming_pull_future.result()
        else:
            while True:
                if not worker.is_alive():
                    streaming_pull_future.cancel()
                    raise RuntimeError("Gmail job worker stopped unexpectedly")
                if request_observer is not None and (
                    not request_observer.is_alive()
                    or not request_observer.emitters
                    or any(not emitter.is_alive() for emitter in request_observer.emitters)
                ):
                    streaming_pull_future.cancel()
                    raise RuntimeError("Gmail reprocess request watcher stopped unexpectedly")
                try:
                    streaming_pull_future.result(timeout=5)
                    break
                except FutureTimeoutError:
                    continue
    except KeyboardInterrupt:
        streaming_pull_future.cancel()


def process_reprocess_requests(
    processor: GmailHistoryProcessor,
    request_directory: Path,
    queue: GmailJobQueue | None = None,
) -> None:
    request_directory.mkdir(parents=True, exist_ok=True)
    for request_path in sorted(request_directory.glob("*.json")):
        try:
            request = json.loads(request_path.read_text(encoding="utf-8"))
            message_id = request.get("message_id")
            if not message_id:
                raise GmailError("Reprocess request has no message_id")
            if queue is None:
                processor.reprocess_message_id(message_id)
            else:
                queue.enqueue("reprocess", message_id, f"request:{request_path.stem}")
            request_path.unlink()
        except (
            GmailError,
            OSError,
            ValueError,
            json.JSONDecodeError,
            RuntimeError,
            sqlite3.Error,
        ):
            logging.exception("Could not process Gmail reprocess request")


class ReprocessRequestHandler(FileSystemEventHandler):
    def __init__(
        self, processor: GmailHistoryProcessor, request_directory: Path, queue: GmailJobQueue
    ) -> None:
        self.processor = processor
        self.request_directory = request_directory
        self.queue = queue
        self.lock = threading.Lock()

    def process_requests(self) -> None:
        with self.lock:
            process_reprocess_requests(self.processor, self.request_directory, self.queue)

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory or event.event_type not in {"created", "modified", "moved"}:
            return
        path = event.dest_path if event.event_type == "moved" else event.src_path
        if path and Path(os.fsdecode(path)).suffix == ".json":
            self.process_requests()


def watch_reprocess_requests(
    processor: GmailHistoryProcessor,
    request_directory: Path,
    queue: GmailJobQueue,
) -> BaseObserver:
    request_directory.mkdir(parents=True, exist_ok=True)
    handler = ReprocessRequestHandler(processor, request_directory, queue)
    observer = Observer()
    observer.schedule(handler, str(request_directory), recursive=False)
    ready = False
    try:
        observer.start()
        handler.process_requests()
        ready = True
        return observer
    finally:
        if not ready:
            observer.stop()
            if observer.is_alive():
                observer.join()


def renew_gmail_watch(
    service: Any,
    topic_name: str,
    processor: GmailHistoryProcessor,
    stop_event: threading.Event,
    initial_delay: int = 6 * 24 * 60 * 60,
    queue: GmailJobQueue | None = None,
    watch_status: GmailWatchStatus | None = None,
) -> None:
    retry_delay = initial_delay
    while not stop_event.wait(retry_delay):
        registered = False
        try:
            with processor._lock:
                watch_response = start_gmail_watch(service, topic_name)
            history_id = watch_response.get("historyId")
            if not history_id:
                raise GmailError("Gmail watch renewal has no historyId")
            registered = True
            if watch_status:
                watch_status.report("registered", expiration=watch_response.get("expiration"))
            if queue is None:
                processor.process_history_id(str(history_id))
            else:
                queue.enqueue("history", str(history_id), f"history:{history_id}")
            expiration = int(watch_response.get("expiration", "0"))
            if expiration:
                seconds_until_expiration = max(
                    0,
                    (expiration / 1000) - time.time(),
                )
                retry_delay = min(
                    6 * 24 * 60 * 60,
                    max(60, seconds_until_expiration - 12 * 60 * 60),
                )
            else:
                retry_delay = 6 * 24 * 60 * 60
        except (
            GmailError,
            GoogleAPICallError,
            OSError,
            ValueError,
            RuntimeError,
            sqlite3.Error,
        ) as exc:
            logging.exception("Gmail watch renewal failed")
            if watch_status and not registered:
                state = "rate_limited" if is_gmail_rate_limit_error(exc) else "renewal_failed"
                watch_status.report(state, error=exc)
            if is_gmail_rate_limit_error(exc):
                retry_delay = 60
            else:
                retry_delay = min(60 * 60, retry_delay * 2)


def watch_renewal_delay(watch_response: dict[str, Any]) -> int:
    expiration = int(watch_response.get("expiration", "0"))
    if not expiration:
        return 6 * 24 * 60 * 60
    seconds_until_expiration = max(
        0,
        (expiration / 1000) - time.time(),
    )
    return min(
        6 * 24 * 60 * 60,
        max(60, seconds_until_expiration - 12 * 60 * 60),
    )


def run_gmail_listener(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="buzz gmail-listen")
    parser.add_argument("--credentials", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--topic", default="buzz-gmail")
    parser.add_argument("--subscription", default="buzz-gmail-transcripts")
    parser.add_argument("--output-directory", required=True)
    parser.add_argument("--state-file")
    parser.add_argument("--pubsub-credentials")
    parser.add_argument("--setup-pubsub", action="store_true")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument(
        "--reprocess-message-id",
        action="append",
        default=[],
    )
    parser.add_argument(
        "--model-size",
        default=WhisperModelSize.SMALL.value,
        choices=[size.value for size in WhisperModelSize],
    )
    parser.add_argument(
        "--model-engine",
        default=GmailEngine.WHISPER.value,
        choices=[engine.value for engine in GmailEngine],
    )
    parser.add_argument("--prompt", default="")
    args = parser.parse_args(argv)

    topic_name = f"projects/{args.project_id}/topics/{args.topic}"
    subscription_path = (
        f"projects/{args.project_id}/subscriptions/{args.subscription}"
    )
    state_file = args.state_file or os.path.join(
        args.output_directory, ".gmail-history.json"
    )

    listener_lock = None
    queue_lock = None
    queue = None
    task_runner = None
    stop_event = threading.Event()
    watch_status = GmailWatchStatus(os.environ.get("BUZZ_GMAIL_WATCH_STATUS_FILE"))
    watch_registered = False
    try:
        lock_dir = Path(user_data_dir("Buzz"))
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_id = hashlib.sha256(subscription_path.encode("utf-8")).hexdigest()
        listener_lock = QLockFile(str(lock_dir / f"gmail-listener-{lock_id}.lock"))
        listener_lock.setStaleLockTime(0)
        if not listener_lock.tryLock(0):
            raise GmailError("A Gmail listener is already using this subscription")
        state_path = os.path.normcase(str(Path(state_file).resolve()))
        queue_lock_id = hashlib.sha256(state_path.encode("utf-8")).hexdigest()
        queue_lock = QLockFile(str(lock_dir / f"gmail-queue-{queue_lock_id}.lock"))
        queue_lock.setStaleLockTime(0)
        if not queue_lock.tryLock(0):
            raise GmailError("A Gmail listener is already using this state file")
        Path(args.output_directory).mkdir(parents=True, exist_ok=True)
        if args.setup_pubsub:
            ensure_pubsub_topic_and_subscription(
                args.project_id,
                args.topic,
                args.subscription,
                args.pubsub_credentials,
            )

        service = create_gmail_service(
            args.credentials, args.token,
            allow_interactive=not args.non_interactive,
            request_limiter=GmailRequestLimiter(stop_event),
        )
        while True:
            try:
                watch_response = start_gmail_watch(service, topic_name)
                break
            except GmailError as exc:
                if not is_gmail_rate_limit_error(exc):
                    raise
                logging.warning("Gmail watch registration rate limited; retrying")
                watch_status.report("rate_limited", error=exc)
        history_id = watch_response.get("historyId")
        if not history_id:
            raise GmailError("Gmail watch response has no historyId")
        watch_registered = True
        watch_status.report("registered", expiration=watch_response.get("expiration"))

        model_engine = GmailEngine(args.model_engine)
        task_runner = GmailTranscriptionRunner(WhisperModelSize(args.model_size), model_engine)
        task_runner.start()
        processor = GmailHistoryProcessor(
            service=service,
            state_file=state_file,
            output_directory=args.output_directory,
            task_runner=task_runner,
            model_size=WhisperModelSize(args.model_size),
            prompt=args.prompt,
            model_engine=model_engine,
        )
        processor.initialize(str(history_id))
        queue = GmailJobQueue(Path(state_file).with_suffix(".jobs.sqlite3"))
        queue.enqueue_reconciliation()
        for message_id in args.reprocess_message_id:
            queue.enqueue("reprocess", message_id)

        subscriber = create_pubsub_subscriber_client(args.pubsub_credentials)
        worker = threading.Thread(
            target=run_gmail_jobs,
            args=(queue, processor, stop_event, task_runner.release_if_idle),
            daemon=True,
        )
        request_directory = Path(args.output_directory) / ".gmail-reprocess-requests"
        renewal_thread = threading.Thread(
            target=renew_gmail_watch,
            args=(
                service,
                topic_name,
                processor,
                stop_event,
                watch_renewal_delay(watch_response),
                queue,
                watch_status,
            ),
            daemon=True,
        )
        request_observer = None
        try:
            request_observer = watch_reprocess_requests(processor, request_directory, queue)
            worker.start()
            renewal_thread.start()
            listen_to_gmail_pubsub(
                subscriber, subscription_path, processor, queue, worker, watch_status,
                request_observer,
            )
        finally:
            if request_observer is not None:
                request_observer.stop()
                request_observer.join()
            processor.stop()
            stop_event.set()
            queue.wake()
            if renewal_thread.is_alive():
                renewal_thread.join(timeout=5)
            if worker.is_alive():
                worker.join(timeout=5)
            subscriber.close()
    except (
        GmailError,
        GoogleAPICallError,
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        logging.exception("Gmail listener failed")
        watch_status.report(
            "listener_failed" if watch_registered else "registration_failed", error=exc
        )
        print(f"Error: {exc}")
        return 1
    finally:
        stop_event.set()
        if queue is not None:
            queue.wake()
        if task_runner:
            task_runner.stop()
        if queue_lock and queue_lock.isLocked():
            queue_lock.unlock()
        if listener_lock and listener_lock.isLocked():
            listener_lock.unlock()
    return 0
