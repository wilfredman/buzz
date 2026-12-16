import datetime
import os
import threading
import time
from types import SimpleNamespace

import pytest

from buzz import gmail_transcriber
from buzz.gmail_transcriber import GmailTranscriptionRunner
from buzz.gmail_engine import GmailEngine
from buzz.headless import HeadlessTaskRunner, current_memory_usage
from buzz.model_loader import ModelType, WhisperModelSize
from buzz.transcriber.transcriber import (
    FileTranscriptionOptions, FileTranscriptionTask, OutputFormat, Segment, TranscriptionOptions,
)


def _fake_gmail_whisper_worker(connection, model_size, engine):
    connection.send(("ready", "test-model"))
    while True:
        task = connection.recv()
        if task.file_path == "crash":
            os._exit(1)
        if task.file_path == "wait":
            time.sleep(30)
        if task.file_path == "error":
            connection.send(("error", "bad audio"))
            continue
        connection.send(("result", [Segment(start=0, end=1, text=task.file_path)]))


def _failing_gmail_whisper_worker(connection, model_size, engine):
    connection.send(("error", "model load failed"))
    connection.close()


def _gmail_task(name):
    return FileTranscriptionTask(
        transcription_options=TranscriptionOptions(),
        file_transcription_options=FileTranscriptionOptions(),
        model_path="test-model",
        file_path=name,
    )


class Signal:
    def __init__(self):
        self.callback = None

    def connect(self, callback):
        self.callback = callback

    def emit(self, value):
        self.callback(value)


class FakeTranscriber:
    def __init__(self, error=None):
        self.error = Signal()
        self.completed = Signal()
        self.error_value = error

    def run(self):
        if self.error_value:
            self.error.emit(self.error_value)
        else:
            self.completed.emit([])


def test_headless_runner_runs_a_task(monkeypatch):
    runner = HeadlessTaskRunner()
    transcriber = FakeTranscriber()
    monkeypatch.setattr(runner, "_create_transcriber", lambda task: transcriber)
    task = SimpleNamespace(source=FileTranscriptionTask.Source.FILE_IMPORT)

    runner._run_task(task)


def test_headless_runner_reports_transcriber_error(monkeypatch):
    runner = HeadlessTaskRunner()
    transcriber = FakeTranscriber(error="transcription failed")
    monkeypatch.setattr(runner, "_create_transcriber", lambda task: transcriber)
    task = SimpleNamespace(source=FileTranscriptionTask.Source.FILE_IMPORT)

    try:
        runner._run_task(task)
    except RuntimeError as exc:
        assert str(exc) == "transcription failed"
    else:
        raise AssertionError("Expected a RuntimeError")


def test_headless_runner_stops_when_interrupted():
    runner = HeadlessTaskRunner()
    runner.stop()

    try:
        runner.run([])
    except InterruptedError:
        raise AssertionError("An empty run should not raise")


def test_current_memory_usage():
    memory = current_memory_usage()

    assert memory["rss_bytes"] > 0
    assert memory["available_bytes"] > 0
    assert memory["total_bytes"] >= memory["available_bytes"]


@pytest.mark.parametrize("engine", [GmailEngine.WHISPER, GmailEngine.FASTER_WHISPER])
def test_gmail_worker_loads_once_and_reuses_model(monkeypatch, engine):
    from buzz.transcriber import whisper_file_transcriber

    calls = []
    model = object()
    tasks = iter([
        SimpleNamespace(file_path="first.wav"),
        SimpleNamespace(file_path="second.wav"),
        None,
    ])
    results = []
    model_options = []
    connection = SimpleNamespace(
        recv=lambda: next(tasks),
        send=results.append,
        close=lambda: None,
    )
    monkeypatch.setattr(
        gmail_transcriber, "TranscriptionModel",
        lambda **kwargs: (
            model_options.append(kwargs)
            or SimpleNamespace(get_local_model_path=lambda: "model.pt")
        ),
    )
    if engine == GmailEngine.FASTER_WHISPER:
        monkeypatch.setattr(
            whisper_file_transcriber.WhisperFileTranscriber, "load_faster_whisper",
            lambda path, cpu_int8: (calls.append(("load", path, cpu_int8)) or model),
        )
        monkeypatch.setattr(
            whisper_file_transcriber.WhisperFileTranscriber, "transcribe_faster_whisper",
            lambda task, loaded_model: calls.append((task.file_path, loaded_model)) or [],
        )
    else:
        monkeypatch.setattr(
            whisper_file_transcriber.WhisperFileTranscriber, "load_openai_whisper",
            lambda path: (calls.append(("load", path)) or (model, False)),
        )
        monkeypatch.setattr(
            whisper_file_transcriber.WhisperFileTranscriber, "transcribe_openai_whisper",
            lambda task, loaded_model: calls.append((task.file_path, loaded_model[0])) or [],
        )
    monkeypatch.setattr(whisper_file_transcriber, "check_file_has_audio_stream", lambda path: None)
    gmail_transcriber._whisper_worker(connection, WhisperModelSize.SMALL, engine)

    load = ("load", "model.pt", True) if engine == GmailEngine.FASTER_WHISPER else ("load", "model.pt")
    assert calls == [load, ("first.wav", model), ("second.wav", model)]
    assert model_options[0]["model_type"] == (
        ModelType.FASTER_WHISPER if engine == GmailEngine.FASTER_WHISPER else ModelType.WHISPER
    )
    assert [state for state, _ in results] == ["ready", "result", "result"]


def test_gmail_worker_downloads_faster_model_in_its_own_process(monkeypatch):
    from buzz.transcriber import whisper_file_transcriber

    paths = iter([None, "model-dir"])
    model = SimpleNamespace(get_local_model_path=lambda: next(paths))
    progress = object()
    downloads = []
    results = []
    monkeypatch.setattr(gmail_transcriber, "TranscriptionModel", lambda **kwargs: model)
    monkeypatch.setattr(
        gmail_transcriber, "ModelDownloader",
        lambda model: SimpleNamespace(signals=SimpleNamespace(progress=progress)),
    )
    monkeypatch.setattr(
        gmail_transcriber, "download_faster_whisper_model",
        lambda **kwargs: downloads.append(kwargs),
    )
    monkeypatch.setattr(
        whisper_file_transcriber.WhisperFileTranscriber, "load_faster_whisper",
        lambda path, cpu_int8: object(),
    )
    gmail_transcriber._whisper_worker(
        SimpleNamespace(send=results.append, recv=lambda: None, close=lambda: None),
        WhisperModelSize.SMALL, GmailEngine.FASTER_WHISPER,
    )
    assert downloads == [{"model": model, "progress": progress, "in_process": True}]
    assert results == [("ready", "model-dir")]


def test_gmail_worker_reports_failed_faster_model_download(monkeypatch):
    results = []
    model = SimpleNamespace(get_local_model_path=lambda: None)
    monkeypatch.setattr(gmail_transcriber, "TranscriptionModel", lambda **kwargs: model)
    monkeypatch.setattr(
        gmail_transcriber, "ModelDownloader",
        lambda model: SimpleNamespace(signals=SimpleNamespace(progress=object())),
    )
    monkeypatch.setattr(gmail_transcriber, "download_faster_whisper_model", lambda **kwargs: "")
    gmail_transcriber._whisper_worker(
        SimpleNamespace(send=results.append, close=lambda: None),
        WhisperModelSize.SMALL, GmailEngine.FASTER_WHISPER,
    )
    assert results == [("error", "fasterwhisper model not found")]


def test_gmail_runner_reuses_process_and_recovers_after_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(gmail_transcriber, "_whisper_worker", _fake_gmail_whisper_worker)
    runner = GmailTranscriptionRunner(WhisperModelSize.SMALL)
    try:
        runner.start()
        runner.prepare()
        process = runner.process
        assert runner.transcribe(_gmail_task("first"))[0].text == "first"
        assert runner.transcribe(_gmail_task("second"))[0].text == "second"
        assert runner.process is process
        task = _gmail_task("voicemail.mp3")
        task.output_directory = str(tmp_path)
        task.file_transcription_options = FileTranscriptionOptions(
            output_formats={OutputFormat.TXT},
            include_txt_details=True,
            source_datetime=datetime.datetime(2025, 1, 2, 3, 4),
            gmail_message_id="test-message",
            received_datetime=datetime.datetime(2026, 11, 5, 14),
            voicemail_date="November 05, 2026",
            voicemail_time="01:53 PM",
        )
        runner.run([task])
        output = next(tmp_path.glob("*.txt")).read_text(encoding="utf-8")
        assert "Gmail message ID: test-message" in output
        assert "Email date: 2025-01-02 03:04:00" in output
        assert "Received date: 2026-11-05 14:00:00" in output
        assert "Voicemail date: November 05, 2026" in output
        assert "Voicemail time: 01:53 PM" in output
        assert "Transcript:\nvoicemail.mp3" in output
        with pytest.raises(RuntimeError, match="bad audio"):
            runner.transcribe(_gmail_task("error"))
        assert runner.transcribe(_gmail_task("after-error"))[0].text == "after-error"
        assert runner.process is process
        with pytest.raises(RuntimeError, match="worker"):
            runner.transcribe(_gmail_task("crash"))
        assert runner.transcribe(_gmail_task("recovered"))[0].text == "recovered"
        assert runner.process is not process
    finally:
        runner.stop()


def test_gmail_runner_reports_initialization_failure(monkeypatch):
    monkeypatch.setattr(gmail_transcriber, "_whisper_worker", _failing_gmail_whisper_worker)
    runner = GmailTranscriptionRunner(WhisperModelSize.SMALL)
    try:
        with pytest.raises(RuntimeError, match="model load failed"):
            runner.prepare()
        assert runner.process is None
    finally:
        runner.stop()


@pytest.mark.parametrize("engine", [GmailEngine.WHISPER, GmailEngine.FASTER_WHISPER])
def test_gmail_runner_releases_idle_model_and_reloads(monkeypatch, engine):
    monkeypatch.setattr(gmail_transcriber, "_whisper_worker", _fake_gmail_whisper_worker)
    clock = SimpleNamespace(now=0.0, monotonic=lambda: clock.now)
    monkeypatch.setattr(gmail_transcriber, "time", clock)
    runner = GmailTranscriptionRunner(WhisperModelSize.SMALL, engine)
    try:
        runner.prepare()
        process = runner.process
        clock.now = 299
        runner.release_if_idle()
        assert runner.process is process

        assert runner.transcribe(_gmail_task("first"))[0].text == "first"
        clock.now = 598
        runner.release_if_idle()
        assert runner.process is process
        clock.now = 599
        runner.release_if_idle()
        assert runner.process is None
        assert not process.is_alive()

        assert runner.transcribe(_gmail_task("second"))[0].text == "second"
        assert runner.process is not process
    finally:
        runner.stop()


def test_gmail_runner_does_not_release_while_model_is_loading(monkeypatch):
    clock = SimpleNamespace(now=600.0, monotonic=lambda: clock.now)
    state = SimpleNamespace(ready=False, alive=True)
    monkeypatch.setattr(gmail_transcriber, "time", clock)
    runner = GmailTranscriptionRunner(WhisperModelSize.SMALL)
    process = SimpleNamespace(
        is_alive=lambda: state.alive,
        terminate=lambda: setattr(state, "alive", False),
        join=lambda timeout: None,
    )
    runner.process = process
    runner.connection = SimpleNamespace(
        poll=lambda timeout=0: state.ready,
        recv=lambda: ("ready", "test-model"),
        close=lambda: None,
    )
    runner.last_activity = 0

    runner.release_if_idle()
    assert runner.process is process
    state.ready = True
    runner.release_if_idle()
    assert runner.ready
    clock.now = 900
    runner.release_if_idle()
    assert runner.process is None
    assert not state.alive


def test_gmail_runner_stop_interrupts_waiting_transcription(monkeypatch):
    monkeypatch.setattr(gmail_transcriber, "_whisper_worker", _fake_gmail_whisper_worker)
    runner = GmailTranscriptionRunner(WhisperModelSize.SMALL)
    errors = []
    waiting = threading.Event()
    try:
        runner.prepare()
        receive = runner._receive

        def receive_task():
            waiting.set()
            return receive()

        monkeypatch.setattr(runner, "_receive", receive_task)

        def transcribe():
            try:
                runner.transcribe(_gmail_task("wait"))
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=transcribe)
        thread.start()
        assert waiting.wait(5)
        runner.stop()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], InterruptedError)
    finally:
        runner.stop()
