import argparse
import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from google.cloud import pubsub_v1
from google.api_core.exceptions import AlreadyExists
from google.api_core.exceptions import GoogleAPICallError

from buzz.gmail import (
    GmailError,
    GmailHistoryExpired,
    create_gmail_service,
    download_message_attachments,
    find_recent_voicemail_message_ids,
    load_pubsub_service_account_credentials,
    list_gmail_history,
    resolve_latest_message_ids,
    start_gmail_watch,
)
from buzz.headless import HeadlessTaskRunner
from buzz.headless import cleanup_interrupted_transcription
from buzz.model_loader import (
    ModelDownloader,
    TranscriptionModel,
    WhisperModelSize,
)
from buzz.transcriber.transcriber import (
    FileTranscriptionOptions,
    FileTranscriptionTask,
    OutputFormat,
    Task,
    TranscriptionOptions,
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
    ) -> None:
        self.service = service
        self.state_file = Path(state_file)
        self.output_directory = output_directory
        self.task_runner = task_runner
        self.model_size = model_size
        self.prompt = prompt
        self.processed_message_ids = self._read_processed_message_ids()
        self._lock = threading.Lock()
        self.stop_event = threading.Event()

    def initialize(self, history_id: str) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.state_file.exists():
            self._write_history_id(history_id)

    def reconcile_recent_voicemails(self, lookback_days: int = 7) -> None:
        message_ids = find_recent_voicemail_message_ids(
            self.service, lookback_days=lookback_days
        )
        new_message_ids = message_ids - self.processed_message_ids
        if new_message_ids:
            self._transcribe_message_ids(new_message_ids)

    def process_history_id(self, history_id: str) -> None:
        with self._lock:
            if self.stop_event.is_set():
                raise InterruptedError("Gmail listener interrupted")
            previous_history_id = self._read_history_id()
            if not previous_history_id:
                self._write_history_id(history_id)
                return

            try:
                history_records = list_gmail_history(
                    self.service, previous_history_id
                )
            except GmailHistoryExpired:
                recovered_ids = find_recent_voicemail_message_ids(self.service)
                if recovered_ids:
                    self._transcribe_message_ids(recovered_ids)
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

            new_message_ids = message_ids - self.processed_message_ids
            if new_message_ids:
                self._transcribe_message_ids(new_message_ids)

            self._write_history_id(history_id)

    def _transcribe_message_ids(self, message_ids: set[str]) -> None:
        latest_message_ids = resolve_latest_message_ids(
            self.service, message_ids
        )
        latest_message_ids -= self.processed_message_ids
        if latest_message_ids:
            self._transcribe_messages(latest_message_ids)
            self.processed_message_ids.update(latest_message_ids)
            self._write_processed_message_ids()

    def reprocess_message_id(self, message_id: str) -> None:
        self.processed_message_ids.discard(message_id)
        self._write_processed_message_ids()
        try:
            self._transcribe_messages({message_id})
        except Exception:
            self._write_processed_message_ids()
            raise
        else:
            self.processed_message_ids.add(message_id)
            self._write_processed_message_ids()

    def _transcribe_messages(self, message_ids: set[str]) -> None:
        with tempfile.TemporaryDirectory(prefix="buzz-gmail-history-") as temp_dir:
            attachments = []
            for message_id in sorted(message_ids):
                attachments.extend(
                    download_message_attachments(
                        self.service, message_id, temp_dir
                    )
                )

            tasks = [
                create_transcription_task(
                    attachment.path,
                    attachment.email_datetime,
                    attachment.filename,
                    self.output_directory,
                    self.model_size,
                    self.prompt,
                    attachment.message_id,
                )
                for attachment in attachments
            ]
            try:
                self.task_runner.run(tasks)
            except Exception:
                for message_id in message_ids:
                    cleanup_interrupted_transcription(
                        self.output_directory,
                        message_id,
                    )
                raise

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

    def _read_processed_message_ids(self) -> set[str]:
        processed_file = self.state_file.with_name(
            f"{self.state_file.stem}.processed.json"
        )
        if not processed_file.exists():
            return set()
        try:
            data = json.loads(processed_file.read_text(encoding="utf-8"))
            return set(data.get("message_ids", []))
        except OSError as exc:
            raise GmailError(
                f"Could not read processed Gmail message state: {exc}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise GmailError(
                f"Invalid processed Gmail message state: {exc}"
            ) from exc

    def _write_processed_message_ids(self) -> None:
        processed_file = self.state_file.with_name(
            f"{self.state_file.stem}.processed.json"
        )
        self._atomic_write_json(
            processed_file,
            {"message_ids": sorted(self.processed_message_ids)},
        )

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


def create_transcription_task(
    file_path: str,
    email_datetime,
    filename: str,
    output_directory: str,
    model_size: WhisperModelSize = WhisperModelSize.SMALL,
    prompt: str = "",
    gmail_message_id: str = "",
) -> FileTranscriptionTask:
    model = TranscriptionModel(whisper_model_size=model_size)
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
) -> None:
    def callback(message) -> None:
        try:
            notification = json.loads(message.data.decode("utf-8"))
            history_id = notification.get("historyId")
            if not history_id:
                raise GmailError("Pub/Sub notification has no historyId")
            processor.process_history_id(str(history_id))
            message.ack()
        except (
            GmailError,
            GoogleAPICallError,
            OSError,
            ValueError,
            json.JSONDecodeError,
            KeyError,
            RuntimeError,
        ):
            logging.exception("Gmail Pub/Sub callback failed")
            message.nack()
            raise

    streaming_pull_future = subscriber.subscribe(
        subscription_path, callback=callback
    )
    try:
        streaming_pull_future.result()
    except KeyboardInterrupt:
        streaming_pull_future.cancel()


def process_reprocess_requests(
    processor: GmailHistoryProcessor,
    request_directory: Path,
) -> None:
    request_directory.mkdir(parents=True, exist_ok=True)
    for request_path in sorted(request_directory.glob("*.json")):
        try:
            request = json.loads(request_path.read_text(encoding="utf-8"))
            message_id = request.get("message_id")
            if not message_id:
                raise GmailError("Reprocess request has no message_id")
            processor.reprocess_message_id(message_id)
            request_path.unlink()
        except (
            GmailError,
            OSError,
            ValueError,
            json.JSONDecodeError,
            RuntimeError,
        ):
            logging.exception("Could not process Gmail reprocess request")


def watch_reprocess_requests(
    processor: GmailHistoryProcessor,
    request_directory: Path,
    stop_event: threading.Event,
) -> None:
    while not stop_event.wait(2):
        process_reprocess_requests(processor, request_directory)


def renew_gmail_watch(
    service: Any,
    topic_name: str,
    processor: GmailHistoryProcessor,
    stop_event: threading.Event,
    initial_delay: int = 6 * 24 * 60 * 60,
) -> None:
    retry_delay = initial_delay
    while not stop_event.wait(retry_delay):
        try:
            watch_response = start_gmail_watch(service, topic_name)
            history_id = watch_response.get("historyId")
            if not history_id:
                raise GmailError("Gmail watch renewal has no historyId")
            processor.process_history_id(str(history_id))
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
        ):
            logging.exception("Gmail watch renewal failed")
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
    parser.add_argument("--prompt", default="")
    args = parser.parse_args(argv)

    topic_name = f"projects/{args.project_id}/topics/{args.topic}"
    subscription_path = (
        f"projects/{args.project_id}/subscriptions/{args.subscription}"
    )
    state_file = args.state_file or os.path.join(
        args.output_directory, ".gmail-history.json"
    )

    try:
        Path(args.output_directory).mkdir(parents=True, exist_ok=True)
        if args.setup_pubsub:
            ensure_pubsub_topic_and_subscription(
                args.project_id,
                args.topic,
                args.subscription,
                args.pubsub_credentials,
            )

        service = create_gmail_service(args.credentials, args.token)
        watch_response = start_gmail_watch(service, topic_name)
        history_id = watch_response.get("historyId")
        if not history_id:
            raise GmailError("Gmail watch response has no historyId")

        processor = GmailHistoryProcessor(
            service=service,
            state_file=state_file,
            output_directory=args.output_directory,
            task_runner=HeadlessTaskRunner(),
            model_size=WhisperModelSize(args.model_size),
            prompt=args.prompt,
        )
        processor.initialize(str(history_id))
        processor.reconcile_recent_voicemails()
        for message_id in args.reprocess_message_id:
            processor.reprocess_message_id(message_id)

        stop_event = threading.Event()
        request_directory = Path(args.output_directory) / ".gmail-reprocess-requests"
        request_thread = threading.Thread(
            target=watch_reprocess_requests,
            args=(processor, request_directory, stop_event),
            daemon=True,
        )
        request_thread.start()
        renewal_thread = threading.Thread(
            target=renew_gmail_watch,
            args=(
                service,
                topic_name,
                processor,
                stop_event,
                watch_renewal_delay(watch_response),
            ),
            daemon=True,
        )
        renewal_thread.start()

        subscriber = create_pubsub_subscriber_client(args.pubsub_credentials)
        try:
            listen_to_gmail_pubsub(subscriber, subscription_path, processor)
        finally:
            processor.stop()
            stop_event.set()
            request_thread.join(timeout=5)
    except (
        GmailError,
        GoogleAPICallError,
        OSError,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"Error: {exc}")
        return 1
    return 0
