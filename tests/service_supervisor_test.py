import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from buzz import service_supervisor
from buzz.gmail_job_queue import GmailJobQueue
from buzz.service_supervisor import ManagedService, ServiceConfig, _check_health


def test_service_restarts_after_backoff(monkeypatch, tmp_path):
    processes = []

    class Process:
        pid = 123
        code = None

        def poll(self):
            return self.code

    def start(*args, **kwargs):
        process = Process()
        processes.append(process)
        return process

    monkeypatch.setattr(service_supervisor.subprocess, "Popen", start)
    monkeypatch.setattr(ManagedService, "_remember_descendants", lambda self: None)
    service = ManagedService("test", ["test"], str(tmp_path), {}, tmp_path / "test.log")
    service.tick(100)
    assert len(processes) == 1
    processes[0].code = 1
    service.tick(101)
    assert service.attention
    assert service.retry_at == 106
    service.tick(105)
    assert len(processes) == 1
    service.tick(106)
    assert len(processes) == 2
    processes[1].code = 1
    service.tick(107)
    assert service.retry_at == 117


def test_start_failure_is_reported_and_retried(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise OSError("test launch failure")

    monkeypatch.setattr(service_supervisor.subprocess, "Popen", fail)
    service = ManagedService("test", ["test"], str(tmp_path), {}, tmp_path / "test.log")
    service.tick(0)
    assert service.process is None
    assert service.attention
    assert service.retry_at == 5


def test_config_rejects_partial_proxy_configuration(tmp_path):
    path = tmp_path / "services.json"
    path.write_text(json.dumps({
        "project_id": "project",
        "output_directory": str(tmp_path),
        "web_username": "admin",
        "caddy_executable": "caddy",
    }))
    with pytest.raises(ValueError, match="Both Caddy paths"):
        ServiceConfig.load(path)


def test_job_status_reports_pending_retries(tmp_path):
    queue = GmailJobQueue(tmp_path / ".gmail-history.jobs.sqlite3")
    queue.enqueue("history", "101")
    job = queue.claim(10**12)
    queue.fail(job[0], 1, "temporary", 10)
    assert service_supervisor._job_status(str(tmp_path)) == (
        "1 queued, 1 retrying", True
    )
    queue.complete(job[0], 20)
    assert service_supervisor._job_status(str(tmp_path)) == (
        "0 queued, 0 retrying", False
    )


def test_health_checks_owned_service_with_authentication():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health" and self.headers.get("Authorization") == "Basic dXNlcjpwYXNz":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
            else:
                self.send_response(401)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        process = SimpleNamespace(pid=os.getpid())
        port = server.server_address[1]
        assert _check_health(process, port, False, "user", "pass") == (True, "")
        assert not _check_health(process, port, False, "user", "wrong")[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_health_does_not_send_credentials_to_unowned_port(monkeypatch):
    monkeypatch.setattr(service_supervisor, "_owns_port", lambda process, port: False)

    def unexpected_connection(*args, **kwargs):
        raise AssertionError("Should not connect to another process")

    monkeypatch.setattr(service_supervisor.http.client, "HTTPConnection", unexpected_connection)
    assert not _check_health(SimpleNamespace(pid=1), 8000, False, "user", "secret")[0]


@pytest.mark.skipif(sys.platform != "win32", reason="Uses Windows process termination")
def test_parent_failure_stops_owned_children_before_restart(tmp_path):
    uv = shutil.which("uv")
    assert uv
    script = (
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        "time.sleep(60)"
    )
    service = ManagedService(
        "test", [uv, "run", "--no-sync", "python", "-c", script],
        os.getcwd(), os.environ.copy(), tmp_path / "process.log",
    )
    try:
        service.tick(time.monotonic())
        assert service.process is not None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            service.tick(time.monotonic())
            if len(service.descendants) >= 2:
                break
            time.sleep(0.1)
        assert len(service.descendants) >= 2
        children = list(service.descendants.values())
        parent = service.process
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"Stop-Process -Id {parent.pid} -Force"],
            check=True,
        )
        parent.wait(timeout=10)
        service.tick(time.monotonic())
        assert service.process is None
        assert not service.restart_blocked
        assert not any(child.is_running() for child in children)
    finally:
        service.stop()
