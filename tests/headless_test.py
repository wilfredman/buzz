from types import SimpleNamespace

from buzz.headless import HeadlessTaskRunner, current_memory_usage
from buzz.transcriber.transcriber import FileTranscriptionTask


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
