import gc
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from typing import List

from PyQt6.QtCore import QCoreApplication

from buzz.model_loader import ModelType
from buzz.transcriber.file_transcriber import FileTranscriber
from buzz.transcriber.transcriber import FileTranscriptionTask


class HeadlessTaskRunner:
    def __init__(self, stop_event: threading.Event | None = None) -> None:
        self.stop_event = stop_event or threading.Event()

    def prepare(self) -> None:
        pass

    def run(self, tasks: List[FileTranscriptionTask]) -> None:
        for task in tasks:
            if self.stop_event.is_set():
                raise InterruptedError("Transcription interrupted")
            self._run_task(task)
            gc.collect()

    def _run_task(self, task: FileTranscriptionTask) -> None:
        if task.source == FileTranscriptionTask.Source.URL_IMPORT:
            self._run_transcriber(FileTranscriber(task), "download")

        transcriber = self._create_transcriber(task)
        self._run_transcriber(transcriber, "run")

    def _create_transcriber(self, task: FileTranscriptionTask):
        from buzz.transcriber.openai_whisper_api_file_transcriber import (
            OpenAIWhisperAPIFileTranscriber,
        )
        from buzz.transcriber.whisper_file_transcriber import WhisperFileTranscriber

        model_type = task.transcription_options.model.model_type
        if model_type == ModelType.OPEN_AI_WHISPER_API:
            return OpenAIWhisperAPIFileTranscriber(task=task)
        if model_type in (
            ModelType.WHISPER_CPP,
            ModelType.HUGGING_FACE,
            ModelType.WHISPER,
            ModelType.FASTER_WHISPER,
        ):
            return WhisperFileTranscriber(task=task)
        raise RuntimeError(f"Unknown model type: {model_type}")

    @staticmethod
    def _run_transcriber(transcriber, method: str) -> None:
        errors = []
        completed = []

        transcriber.error.connect(errors.append)
        transcriber.completed.connect(completed.append)
        getattr(transcriber, method)()

        if errors:
            raise RuntimeError(errors[0])
        if not completed:
            raise RuntimeError("Transcriber finished without reporting completion")

    def stop(self) -> None:
        self.stop_event.set()


class HeadlessApplication(QCoreApplication):
    def __init__(self, argv: List[str]) -> None:
        super().__init__(argv)
        self.tasks: List[FileTranscriptionTask] = []
        self.cleanup_callbacks = []
        self.stop_event = threading.Event()
        self._install_signal_handlers()

    def _install_signal_handlers(self) -> None:
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(signal_number, self._handle_shutdown_signal)
            except (OSError, ValueError):
                pass

    def _handle_shutdown_signal(self, _signum, _frame) -> None:
        self.stop_event.set()

    def add_task(
        self, task: FileTranscriptionTask, quit_on_complete: bool = False
    ) -> None:
        self.tasks.append(task)

    def register_cleanup(self, callback) -> None:
        self.cleanup_callbacks.append(callback)

    def cleanup(self) -> None:
        for callback in self.cleanup_callbacks:
            callback()
        self.cleanup_callbacks.clear()

    def run(self) -> int:
        try:
            HeadlessTaskRunner(self.stop_event).run(self.tasks)
        except InterruptedError:
            logging.info("Headless transcription interrupted")
            return 130
        except Exception as exc:
            logging.exception("Headless transcription failed")
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        finally:
            self.cleanup()
            gc.collect()
        return 0


def cleanup_interrupted_transcription(
    output_directory: str,
    message_id: str,
) -> None:
    output_root = Path(output_directory)
    for path in output_root.glob(f"*{message_id[:12]}*"):
        if path.is_file():
            path.unlink(missing_ok=True)


def current_memory_usage() -> dict[str, int]:
    import psutil

    process = psutil.Process(os.getpid())
    return {
        "rss_bytes": process.memory_info().rss,
        "available_bytes": psutil.virtual_memory().available,
        "total_bytes": psutil.virtual_memory().total,
    }
