import datetime
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from buzz.transcript_text import REPROCESS_STAGING_PREFIX


@dataclass(frozen=True)
class ConnectionInfo:
    peer_ip: str | None
    started_at: str
    user_agent: str


class TranscriptEvents(FileSystemEventHandler):
    MAX_PENDING_PATHS = 4096

    def __init__(self, directory: str, max_clients: int) -> None:
        self.root = Path(directory).absolute()
        self.max_clients = max_clients
        self.condition = threading.Condition()
        self.start_lock = threading.Lock()
        self.clients: dict[object, ConnectionInfo] = {}
        self.revision = 0
        self.observer: BaseObserver | None = None
        self.pending_paths: set[Path] = set()
        self.needs_full_scan = False

    def start(self) -> None:
        with self.start_lock:
            with self.condition:
                if self._is_running():
                    return
                previous = self.observer
                self.observer = None
                if previous is not None:
                    self._schedule_full_scan()
            if previous is not None:
                previous.stop()
                previous.join()
            observer = Observer()
            observer.schedule(self, str(self.root), recursive=True)
            started = False
            try:
                observer.start()
                started = True
            finally:
                if not started:
                    observer.stop()
                    if observer.is_alive():
                        observer.join()
            with self.condition:
                self.observer = observer

    def subscribe(self, peer_ip: str | None, user_agent: str) -> tuple[object, int] | None:
        with self.condition:
            if len(self.clients) >= self.max_clients:
                return None
        self.start()
        with self.condition:
            if len(self.clients) >= self.max_clients:
                return None
            client = object()
            self.clients[client] = ConnectionInfo(
                peer_ip=peer_ip,
                started_at=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                user_agent=user_agent,
            )
            return client, self.revision

    def unsubscribe(self, client: object) -> None:
        with self.condition:
            self.clients.pop(client, None)

    def connections(self) -> tuple[ConnectionInfo, ...]:
        with self.condition:
            return tuple(self.clients.values())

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
            return self._is_running()

    def _is_running(self) -> bool:
        return bool(
            self.observer is not None
            and self.observer.is_alive()
            and self.observer.emitters
            and all(emitter.is_alive() for emitter in self.observer.emitters)
        )

    def take_changes(self) -> tuple[set[Path], bool]:
        with self.condition:
            paths, full_scan = self.pending_paths, self.needs_full_scan
            self.pending_paths = set()
            self.needs_full_scan = False
            return paths, full_scan

    def _schedule_full_scan(self) -> None:
        self.pending_paths.clear()
        self.needs_full_scan = True

    def _add_paths(self, paths: set[Path]) -> None:
        if self.needs_full_scan:
            return
        for path in paths:
            if path not in self.pending_paths and len(self.pending_paths) >= self.MAX_PENDING_PATHS:
                self._schedule_full_scan()
                return
            self.pending_paths.add(path)

    def restore_changes(self, paths: set[Path], full_scan: bool) -> None:
        with self.condition:
            if full_scan:
                self._schedule_full_scan()
            else:
                self._add_paths(paths)

    def close(self) -> None:
        with self.start_lock:
            with self.condition:
                observer, self.observer = self.observer, None
                if observer is not None:
                    self._schedule_full_scan()
            if observer is not None:
                observer.stop()
                observer.join()

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        if event.is_directory and event.event_type == "modified":
            return
        paths = (event.src_path, getattr(event, "dest_path", ""))
        changed = set()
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
                changed.add(relative)
        if changed:
            with self.condition:
                if event.is_directory:
                    self._schedule_full_scan()
                else:
                    self._add_paths(changed)
                self.revision += 1
                self.condition.notify_all()
