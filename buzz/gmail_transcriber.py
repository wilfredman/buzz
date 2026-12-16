from __future__ import annotations

import logging
import multiprocessing
import threading
import time
from functools import partial
from multiprocessing.connection import Connection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from multiprocessing.connection import PipeConnection

from buzz.headless import HeadlessTaskRunner
from buzz.gmail_engine import GmailEngine
from buzz.model_loader import (
    ModelDownloader, ModelType, TranscriptionModel, WhisperModelSize,
    download_faster_whisper_model,
)
from buzz.transcriber.file_transcriber import FileTranscriber
from buzz.transcriber.transcriber import FileTranscriptionTask, Segment


def _whisper_worker(
    connection: Connection | PipeConnection, model_size: WhisperModelSize, engine: GmailEngine,
) -> None:
    from buzz.transcriber.whisper_file_transcriber import (
        WhisperFileTranscriber, check_file_has_audio_stream,
    )

    try:
        model = TranscriptionModel(
            model_type=gmail_model_type(engine), whisper_model_size=model_size,
        )
        path = model.get_local_model_path()
        if path is None:
            downloader = ModelDownloader(model=model)
            if engine == GmailEngine.FASTER_WHISPER:
                download_faster_whisper_model(
                    model=model, progress=downloader.signals.progress, in_process=True,
                )
            else:
                downloader.run()
            path = model.get_local_model_path()
        if path is None:
            raise RuntimeError(f"{engine.value} model not found")
        if engine == GmailEngine.FASTER_WHISPER:
            loaded_faster = WhisperFileTranscriber.load_faster_whisper(path, cpu_int8=True)
            transcribe = partial(
                WhisperFileTranscriber.transcribe_faster_whisper, loaded_model=loaded_faster,
            )
        else:
            loaded_whisper = WhisperFileTranscriber.load_openai_whisper(path)
            transcribe = partial(
                WhisperFileTranscriber.transcribe_openai_whisper, loaded_model=loaded_whisper,
            )
        connection.send(("ready", path))
        logging.info("Gmail transcription model loaded")
        while True:
            task = connection.recv()
            if task is None:
                break
            try:
                if not task.file_path:
                    raise ValueError("Gmail transcription has no audio file")
                check_file_has_audio_stream(task.file_path)
                segments = transcribe(task)
            except Exception as exc:
                logging.exception("Gmail transcription failed")
                connection.send(("error", str(exc)))
            else:
                connection.send(("result", segments))
    except EOFError:
        pass
    except Exception as exc:
        logging.exception("Gmail transcription worker failed")
        try:
            connection.send(("error", str(exc)))
        except (BrokenPipeError, EOFError, OSError):
            logging.exception("Could not report Gmail transcription worker failure")
    finally:
        connection.close()


def gmail_model_type(engine: GmailEngine) -> ModelType:
    if engine == GmailEngine.FASTER_WHISPER:
        return ModelType.FASTER_WHISPER
    return ModelType.WHISPER


class _GmailFileTranscriber(FileTranscriber):
    def __init__(self, task: FileTranscriptionTask, runner: "GmailTranscriptionRunner"):
        super().__init__(task)
        self.runner = runner

    def transcribe(self) -> list[Segment]:
        return self.runner.transcribe(self.transcription_task)


class GmailTranscriptionRunner(HeadlessTaskRunner):
    IDLE_TIMEOUT_SECONDS = 5 * 60

    def __init__(
        self, model_size: WhisperModelSize, engine: GmailEngine = GmailEngine.WHISPER,
    ) -> None:
        super().__init__()
        self.model_size = model_size
        self.engine = engine
        self.process: multiprocessing.Process | None = None
        self.connection: Connection | PipeConnection | None = None
        self.ready = False
        self.process_lock = threading.RLock()
        self.last_activity: float | None = None

    def start(self) -> None:
        with self.process_lock:
            if self.stop_event.is_set():
                raise InterruptedError("Transcription interrupted")
            if self.process is not None:
                return
            parent, child = multiprocessing.Pipe()
            process = multiprocessing.Process(
                target=_whisper_worker, args=(child, self.model_size, self.engine), daemon=True,
            )
            try:
                process.start()
            except (OSError, RuntimeError):
                parent.close()
                child.close()
                raise
            child.close()
            self.connection = parent
            self.process = process
            self.ready = False
            self.last_activity = time.monotonic()

    def _receive(self) -> tuple[str, object]:
        connection = self.connection
        process = self.process
        if connection is None or process is None:
            if self.stop_event.is_set():
                raise InterruptedError("Transcription interrupted")
            raise RuntimeError("Gmail transcription worker is not running")
        try:
            while not self.stop_event.is_set():
                if connection.poll(0.5):
                    return connection.recv()
                if not process.is_alive():
                    raise RuntimeError("Gmail transcription worker exited unexpectedly")
        except (EOFError, OSError) as exc:
            if self.stop_event.is_set():
                raise InterruptedError("Transcription interrupted") from exc
            raise RuntimeError("Gmail transcription worker disconnected") from exc
        raise InterruptedError("Transcription interrupted")

    def prepare(self) -> None:
        if self.ready:
            return
        self.start()
        try:
            state, value = self._receive()
            if state != "ready":
                raise RuntimeError(f"Could not load Gmail transcription model: {value}")
            self.ready = True
            self.last_activity = time.monotonic()
            logging.info("Gmail transcription worker is ready")
        except (RuntimeError, InterruptedError):
            self._stop_process()
            raise

    def _create_transcriber(self, task: FileTranscriptionTask) -> FileTranscriber:
        return _GmailFileTranscriber(task, self)

    def transcribe(self, task: FileTranscriptionTask) -> list[Segment]:
        self.prepare()
        connection = self.connection
        if connection is None:
            raise RuntimeError("Gmail transcription worker is not running")
        started = time.monotonic()
        try:
            connection.send(task)
            state, value = self._receive()
        except (EOFError, OSError, RuntimeError, InterruptedError) as exc:
            self._stop_process()
            if isinstance(exc, (RuntimeError, InterruptedError)):
                raise
            raise RuntimeError("Gmail transcription worker disconnected") from exc
        finally:
            if self.process is not None:
                self.last_activity = time.monotonic()
        if state != "result":
            raise RuntimeError(f"Gmail transcription failed: {value}")
        if not isinstance(value, list) or not all(isinstance(item, Segment) for item in value):
            self._stop_process()
            raise RuntimeError("Gmail transcription worker returned invalid segments")
        logging.info("Gmail transcription completed in %.1f seconds", time.monotonic() - started)
        return value

    def release_if_idle(self) -> None:
        with self.process_lock:
            if self.process is not None and not self.ready:
                try:
                    if self.connection is not None and (
                        self.connection.poll() or not self.process.is_alive()
                    ):
                        self.prepare()
                except (EOFError, OSError, RuntimeError):
                    if not self.stop_event.is_set():
                        logging.exception("Could not initialize Gmail transcription worker")
                        self._stop_process()
                return
            if (
                self.process is not None
                and self.last_activity is not None
                and time.monotonic() - self.last_activity >= self.IDLE_TIMEOUT_SECONDS
            ):
                logging.info("Releasing idle Gmail transcription model")
                self._stop_process()

    def _stop_process(self) -> None:
        with self.process_lock:
            process, connection = self.process, self.connection
            self.process = None
            self.connection = None
            self.ready = False
            self.last_activity = None
            if process is not None:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=5)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=5)
                if process.is_alive():
                    logging.error("Gmail transcription worker could not be stopped")
            if connection is not None:
                connection.close()

    def stop(self) -> None:
        super().stop()
        self._stop_process()
