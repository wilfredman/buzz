import os
import threading
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from buzz.transcript_text import REPROCESS_STAGING_PREFIX


class TranscriptEvents(FileSystemEventHandler):
    def __init__(self, directory: str, max_clients: int) -> None:
        self.root = Path(directory).absolute()
        self.max_clients = max_clients
        self.condition = threading.Condition()
        self.clients: set[object] = set()
        self.revision = 0
        self.observer: BaseObserver | None = None

    def subscribe(self) -> tuple[object, int] | None:
        with self.condition:
            if len(self.clients) >= self.max_clients:
                return None
            if self.observer is None or not self.observer.is_alive():
                observer = Observer()
                observer.schedule(self, str(self.root), recursive=True)
                observer.start()
                self.observer = observer
            client = object()
            self.clients.add(client)
            return client, self.revision

    def unsubscribe(self, client: object) -> None:
        with self.condition:
            self.clients.discard(client)

    def publish(self) -> None:
        with self.condition:
            self.revision += 1
            self.condition.notify_all()

    def wait(self, revision: int, timeout: float) -> int:
        with self.condition:
            self.condition.wait_for(lambda: self.revision != revision, timeout)
            return self.revision

    def is_running(self) -> bool:
        with self.condition:
            return self.observer is not None and self.observer.is_alive()

    def close(self) -> None:
        with self.condition:
            observer, self.observer = self.observer, None
        if observer is not None:
            observer.stop()
            observer.join()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        if event.is_directory and event.event_type == "modified":
            return
        paths = (event.src_path, getattr(event, "dest_path", ""))
        for value in paths:
            if not value:
                continue
            path = Path(os.fsdecode(value)).absolute()
            try:
                relative = path.relative_to(self.root)
            except ValueError:
                continue
            if any(part.startswith(REPROCESS_STAGING_PREFIX) for part in relative.parts):
                continue
            if event.is_directory or path.suffix.lower() == ".txt":
                self.publish()
                return
