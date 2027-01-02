import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from buzz import service_supervisor
from buzz.gmail_job_queue import GmailJobQueue
from buzz.service_supervisor import ManagedService, ServiceConfig, _check_health


@pytest.mark.parametrize("configured", [False, True])
def test_services_resolves_installed_or_explicit_config(monkeypatch, tmp_path, configured):
    default_dir = tmp_path / "user-data"
    explicit = tmp_path / "explicit.json"
    monkeypatch.setattr(service_supervisor, "user_data_dir", lambda name: str(default_dir))
    monkeypatch.setattr(service_supervisor, "QApplication", MagicMock())
    critical = MagicMock()
    monkeypatch.setattr(service_supervisor.QMessageBox, "critical", critical)
    load = MagicMock(side_effect=ValueError("test config"))
    monkeypatch.setattr(ServiceConfig, "load", load)

    args = ["--config", str(explicit)] if configured else []
    assert service_supervisor.run_services(args) == 1
    load.assert_called_once_with(
        explicit if configured else default_dir / "service-supervisor.json"
    )
    critical.assert_called_once()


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


def test_supervisor_prunes_exited_children_but_retains_live_detached_children(
    monkeypatch, tmp_path,
):
    child = MagicMock(pid=101)
    detached = MagicMock(pid=102)
    exited = MagicMock(pid=103)
    for process in (child, detached, exited):
        process.is_running.return_value = True
    root = SimpleNamespace(children=MagicMock(return_value=[child, detached, exited]))
    monkeypatch.setattr(service_supervisor.psutil, "Process", lambda pid: root)
    monkeypatch.setattr(
        service_supervisor.psutil, "wait_procs", lambda processes, timeout: (processes, []),
    )
    service = ManagedService("test", [], str(tmp_path), {}, tmp_path / "test.log")
    service.process = SimpleNamespace(
        pid=100, poll=lambda: None, terminate=MagicMock(), wait=MagicMock(),
    )

    service._remember_descendants()
    exited.is_running.return_value = False
    root.children.return_value = [child]
    service._remember_descendants()
    assert service.descendants == {101: child, 102: detached}

    assert service.stop()
    child.terminate.assert_called_once()
    detached.terminate.assert_called_once()
    exited.terminate.assert_not_called()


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


def test_configured_web_title_is_passed_to_service(tmp_path, monkeypatch):
    path = tmp_path / "services.json"
    path.write_text(json.dumps({
        "project_id": "project",
        "output_directory": str(tmp_path),
        "web_username": "admin",
        "web_title": "Family voicemail",
        "model_engine": "fasterwhisper",
    }), encoding="utf-8")
    config = ServiceConfig.load(path)
    monkeypatch.setattr(service_supervisor, "user_log_dir", lambda name: str(tmp_path))
    monkeypatch.setattr(service_supervisor, "_buzz_command", lambda: (["buzz"], str(tmp_path)))
    monkeypatch.setattr(service_supervisor.ServiceTray, "tick", lambda self: None)

    class TrayIcon:
        def __init__(self, icon):
            pass

        def setContextMenu(self, menu):
            pass

        def setToolTip(self, text):
            pass

        def show(self):
            pass

        def hide(self):
            pass

    class Menu:
        def addAction(self, *args):
            return SimpleNamespace(setEnabled=lambda enabled: None)

        def addSeparator(self):
            pass

    class Timer:
        def __init__(self):
            self.timeout = SimpleNamespace(connect=lambda callback: None)

        def start(self, interval):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(service_supervisor, "QSystemTrayIcon", TrayIcon)
    monkeypatch.setattr(service_supervisor, "QMenu", Menu)
    monkeypatch.setattr(service_supervisor, "QTimer", Timer)
    monkeypatch.setattr(service_supervisor, "QIcon", lambda path: None)
    app = SimpleNamespace(aboutToQuit=SimpleNamespace(connect=lambda callback: None))
    tray = service_supervisor.ServiceTray(app, config, "secret")
    try:
        assert tray.auth_command == [sys.executable, "-m", "buzz", "gmail-reauthorize"]
        assert tray.web.command[-2:] == ["--title", "Family voicemail"]
        position = tray.listener.command.index("--model-engine")
        assert tray.listener.command[position + 1] == "fasterwhisper"
    finally:
        tray.shutdown()


@pytest.mark.parametrize("title", ["", "  ", 42])
def test_config_rejects_invalid_web_title(tmp_path, title):
    path = tmp_path / "services.json"
    path.write_text(json.dumps({
        "project_id": "project", "output_directory": str(tmp_path),
        "web_username": "admin", "web_title": title,
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="web_title"):
        ServiceConfig.load(path)


@pytest.mark.parametrize("engine", ["other", "", None, []])
def test_config_rejects_invalid_model_engine(tmp_path, engine):
    path = tmp_path / "services.json"
    path.write_text(json.dumps({
        "project_id": "project", "output_directory": str(tmp_path),
        "web_username": "admin", "model_engine": engine,
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="model_engine"):
        ServiceConfig.load(path)


def test_job_status_reports_failed_jobs(tmp_path):
    queue = GmailJobQueue(tmp_path / ".gmail-history.jobs.sqlite3")
    queue.enqueue("history", "101")
    job = queue.claim(10**12)
    queue.fail(job[0], 1, "temporary", 10)
    assert service_supervisor._job_status(str(tmp_path)) == (
        "0 queued, 1 failed", True, False
    )
    queue.complete(job[0], 20)
    assert service_supervisor._job_status(str(tmp_path)) == (
        "0 queued, 0 failed", False, False
    )


def test_job_status_identifies_quota_and_clears_after_recovery(tmp_path):
    queue = GmailJobQueue(tmp_path / ".gmail-history.jobs.sqlite3")
    queue.enqueue("message", "123")
    job = queue.claim(10**12)
    queue.fail(job[0], 1, 'HTTP 403: "reason": "rateLimitExceeded"', 10)
    assert service_supervisor._job_status(str(tmp_path)) == (
        "Gmail rate limited; 0 queued, 1 failed", True, True
    )
    queue.complete(job[0], 20)
    assert service_supervisor._job_status(str(tmp_path)) == (
        "0 queued, 0 failed", False, False
    )


def test_watch_status_distinguishes_registration_failure_and_expiry(tmp_path, monkeypatch):
    path = tmp_path / "watch.json"
    assert service_supervisor._watch_status(path, True, 5) == ("Checking", False)
    assert service_supervisor._watch_status(path, True, 61)[1]
    path.write_text(json.dumps({
        "state": "registered", "expiration": "2000000"
    }), encoding="utf-8")
    monkeypatch.setattr(service_supervisor.time, "time", lambda: 1000)
    assert service_supervisor._watch_status(path, True, 5) == (
        "Registered; delivery not verified", False
    )
    assert service_supervisor._watch_status(path, False, 5)[1]
    monkeypatch.setattr(service_supervisor.time, "time", lambda: 2001)
    assert service_supervisor._watch_status(path, True, 5) == (
        "Watch expired; see service logs", True
    )
    path.write_text(json.dumps({
        "state": "renewal_failed", "error_type": "GmailError"
    }), encoding="utf-8")
    assert service_supervisor._watch_status(path, True, 5) == (
        "Renewal failed (GmailError); see service logs", True
    )
    path.write_text('{"state": "rate_limited"}', encoding="utf-8")
    assert service_supervisor._watch_status(path, True, 5) == (
        "Gmail rate limited; retrying", True
    )
    assert service_supervisor._watch_status(path, False, 5) == (
        "Listener stopped; see service logs", True
    )
    path.write_text('{"state": []}', encoding="utf-8")
    assert service_supervisor._watch_status(path, True, 5)[1]


def test_watch_status_shows_latest_notification_in_local_time(tmp_path, monkeypatch):
    path = tmp_path / "watch.json"
    path.write_text(json.dumps({
        "state": "registered", "expiration": "9999999999999",
        "last_notification": 1760000000,
    }), encoding="utf-8")
    monkeypatch.setattr(service_supervisor.time, "time", lambda: 1760000100)
    local_time = datetime.datetime.fromtimestamp(1760000000).strftime("%Y-%m-%d %H:%M:%S")

    assert service_supervisor._watch_status(path, True, 5) == (
        f"Registered; last notification: {local_time} (local)", False
    )
    monkeypatch.setattr(service_supervisor.time, "time", lambda: 1769000000)
    assert service_supervisor._watch_status(path, True, 5) == (
        f"Registered; last notification: {local_time} (local)", False
    )
    assert service_supervisor._watch_status(path, False, 5) == (
        "Listener stopped; see service logs", True
    )

    path.write_text(json.dumps({
        "state": "renewal_failed", "error_type": "GmailError",
        "last_notification": 1760000000,
    }), encoding="utf-8")
    assert service_supervisor._watch_status(path, True, 5) == (
        "Renewal failed (GmailError); see service logs", True
    )


@pytest.mark.parametrize("timestamp", [True, "invalid", {}, float("nan"), 10**30])
def test_watch_status_rejects_invalid_notification_timestamps(tmp_path, timestamp):
    path = tmp_path / "watch.json"
    path.write_text(json.dumps({
        "state": "registered", "last_notification": timestamp,
    }), encoding="utf-8")

    assert service_supervisor._watch_status(path, True, 5) == (
        "Status unavailable; see service logs", True
    )


def test_restarting_listener_uses_fresh_watch_status(tmp_path):
    tray = object.__new__(service_supervisor.ServiceTray)
    tray.log_dir = tmp_path
    tray.watch_status_path = tmp_path / "old.json"
    tray.watch_status_path.write_text('{"state": "registered"}', encoding="utf-8")
    tray.listener = SimpleNamespace(env={})

    tray._prepare_watch_status()

    assert not (tmp_path / "old.json").exists()
    assert not tray.watch_status_path.exists()
    assert tray.listener.env["BUZZ_GMAIL_WATCH_STATUS_FILE"] == str(tray.watch_status_path)
    assert service_supervisor._watch_status(tray.watch_status_path, True, 0) == (
        "Checking", False
    )


def test_tray_displays_watch_result_and_warns_on_failure(tmp_path):
    class Action:
        def setText(self, text):
            self.text = text

    messages = []
    listener = SimpleNamespace(
        name="Gmail listener", process=SimpleNamespace(poll=lambda: None),
        restart_blocked=False, started_at=time.monotonic(), detail="", attention=False,
        tick=lambda now: None,
    )
    tray = object.__new__(service_supervisor.ServiceTray)
    tray.auth_process = None
    tray.auth_paused = False
    tray.listener = listener
    tray.services = [listener]
    tray.watch_status_path = tmp_path / "watch.json"
    tray.watch_action = Action()
    tray.actions = {listener.name: Action()}
    tray.icon = SimpleNamespace(
        showMessage=lambda *args: messages.append(args),
        setToolTip=lambda text: None,
    )
    tray.last_attention = {}
    tray.next_job_check = float("inf")
    tray.next_health_check = float("inf")
    tray.jobs_detail = "0 queued"
    tray._finish_health_checks = lambda now: None
    tray.watch_status_path.write_text(
        '{"state": "registered", "expiration": "9999999999999"}', encoding="utf-8"
    )

    tray.tick()
    assert tray.watch_action.text == "Gmail watch: Registered; delivery not verified"
    assert not messages

    tray.watch_status_path.write_text(json.dumps({
        "state": "registered", "expiration": "9999999999999",
        "last_notification": 1760000000,
    }), encoding="utf-8")
    tray.tick()
    local_time = datetime.datetime.fromtimestamp(1760000000).strftime("%Y-%m-%d %H:%M:%S")
    assert tray.watch_action.text == (
        f"Gmail watch: Registered; last notification: {local_time} (local)"
    )
    assert not messages

    tray.watch_status_path.write_text(
        '{"state": "renewal_failed", "error_type": "GmailError"}', encoding="utf-8"
    )
    tray.tick()
    assert tray.watch_action.text == (
        "Gmail watch: Renewal failed (GmailError); see service logs"
    )
    assert len(messages) == 1


def test_tray_notifies_once_when_failure_changes_to_quota(monkeypatch, tmp_path):
    class Action:
        def setText(self, text):
            self.text = text

    messages = []
    listener = SimpleNamespace(
        name="Gmail listener", process=SimpleNamespace(poll=lambda: None),
        restart_blocked=False, started_at=time.monotonic(), detail="", attention=False,
        tick=lambda now: None,
    )
    tray = object.__new__(service_supervisor.ServiceTray)
    tray.auth_process = None
    tray.auth_paused = False
    tray.listener = listener
    tray.services = [listener]
    tray.config = SimpleNamespace(output_directory=str(tmp_path))
    tray.watch_status_path = tmp_path / "watch.json"
    tray.watch_status_path.write_text(
        '{"state": "registered", "expiration": "9999999999999"}', encoding="utf-8"
    )
    tray.watch_action = Action()
    tray.jobs_action = Action()
    tray.actions = {listener.name: Action()}
    tray.icon = SimpleNamespace(
        showMessage=lambda *args: messages.append(args),
        setToolTip=lambda text: None,
    )
    tray.last_attention = {"Gmail jobs": True}
    tray.next_job_check = 0
    tray.next_health_check = float("inf")
    tray.jobs_detail = "0 queued, 1 failed"
    tray._finish_health_checks = lambda now: None
    monkeypatch.setattr(
        service_supervisor, "_job_status",
        lambda directory: ("Gmail rate limited; 0 queued, 1 failed", True, True),
    )
    tray.tick()
    assert len(messages) == 1
    assert "rate limited" in messages[0][1]
    tray.next_job_check = 0
    tray.tick()
    assert len(messages) == 1


@pytest.fixture
def reconnect_tray(monkeypatch, tmp_path):
    tray = object.__new__(service_supervisor.ServiceTray)
    tray.listener = SimpleNamespace(
        name="Gmail listener", restart_blocked=False, stop=MagicMock(return_value=True),
        tick=MagicMock(), process=None, env={}, detail="", attention=False,
        retry_at=100, failures=2, started_at=0,
    )
    tray.web = SimpleNamespace(
        name="Transcript web server", restart_blocked=False, stop=MagicMock(return_value=True),
        tick=MagicMock(), process=None, detail="", attention=False, retry_at=100, failures=2,
    )
    tray.proxy = SimpleNamespace(
        name="HTTPS proxy", tick=MagicMock(), detail="Running", attention=False,
    )
    tray.services = [tray.listener, tray.web, tray.proxy]
    tray.auth_paused = False
    tray.auth_process = None
    tray.auth_action = MagicMock()
    tray.backup_locations = service_supervisor.BackupLocations(tmp_path / "paths.sqlite3")
    tray.auth_command = ["buzz", "gmail-reauthorize"]
    tray.auth_cwd = None
    tray.icon = MagicMock()
    tray.watch_action = MagicMock()
    tray.actions = {service.name: MagicMock() for service in tray.services}
    tray.watch_status_path = None
    tray.last_attention = {}
    tray.jobs_detail = "0 queued"
    tray.next_job_check = float("inf")
    tray.next_health_check = float("inf")
    tray.web_failures = 2
    tray._finish_health_checks = MagicMock()
    tray._start_health_checks = MagicMock()
    tray._prepare_watch_status = MagicMock()
    monkeypatch.setattr(
        service_supervisor.QMessageBox, "question",
        MagicMock(return_value=service_supervisor.QMessageBox.StandardButton.Yes),
    )
    monkeypatch.setattr(service_supervisor.QMessageBox, "warning", MagicMock())
    return tray


@pytest.mark.parametrize("exit_code", [0, 1])
def test_reconnect_pauses_services_and_resumes_after_sign_in(monkeypatch, reconnect_tray, exit_code):
    tray = reconnect_tray
    process = MagicMock()
    process.poll.side_effect = [None, exit_code]
    popen = MagicMock(return_value=process)
    monkeypatch.setattr(service_supervisor.subprocess, "Popen", popen)

    tray.reconnect_gmail()
    tray.reconnect_gmail()
    assert tray.auth_paused
    assert tray.auth_process is process
    tray.listener.stop.assert_called_once()
    tray.web.stop.assert_called_once()
    popen.assert_called_once()
    tray.auth_action.setEnabled.assert_called_once_with(False)

    tray.tick()
    tray.listener.tick.assert_not_called()
    tray.web.tick.assert_not_called()
    tray.proxy.tick.assert_called_once()
    assert tray.auth_paused
    tray.watch_action.setText.assert_called_with("Gmail watch: Waiting for Gmail sign-in")

    tray.tick()
    assert not tray.auth_paused
    assert tray.auth_process is None
    tray.listener.tick.assert_called_once()
    tray.web.tick.assert_called_once()
    assert tray.listener.retry_at == tray.web.retry_at == 0
    assert tray.listener.failures == tray.web.failures == tray.web_failures == 0
    tray.auth_action.setEnabled.assert_called_with(True)
    expected = "Gmail reconnected" if exit_code == 0 else "Gmail sign-in did not complete"
    assert expected in tray.icon.showMessage.call_args.args[1]


def test_reconnect_does_not_start_if_service_stop_fails(monkeypatch, reconnect_tray):
    tray = reconnect_tray
    tray.web.stop.return_value = False
    popen = MagicMock()
    monkeypatch.setattr(service_supervisor.subprocess, "Popen", popen)

    tray.reconnect_gmail()

    popen.assert_not_called()
    assert not tray.auth_paused
    assert tray.listener.retry_at == 0
    assert tray.web.restart_blocked
    service_supervisor.QMessageBox.warning.assert_called_once()


def test_reconnect_resumes_services_if_process_start_fails(monkeypatch, reconnect_tray):
    tray = reconnect_tray
    monkeypatch.setattr(
        service_supervisor.subprocess, "Popen", MagicMock(side_effect=OSError("cannot launch"))
    )

    tray.reconnect_gmail()

    assert not tray.auth_paused
    assert tray.auth_process is None
    assert tray.listener.retry_at == tray.web.retry_at == 0
    service_supervisor.QMessageBox.warning.assert_called_once()


def test_reconnect_cancelled_before_stopping_services(monkeypatch, reconnect_tray):
    tray = reconnect_tray
    service_supervisor.QMessageBox.question.return_value = (
        service_supervisor.QMessageBox.StandardButton.No
    )
    popen = MagicMock()
    monkeypatch.setattr(service_supervisor.subprocess, "Popen", popen)

    tray.reconnect_gmail()

    tray.listener.stop.assert_not_called()
    tray.web.stop.assert_not_called()
    popen.assert_not_called()
    assert not tray.auth_paused


def test_backup_pauses_services_and_resumes_after_completion(monkeypatch, reconnect_tray, tmp_path):
    tray = reconnect_tray
    tray.config = SimpleNamespace(output_directory=str(tmp_path / "source"))
    tray.backup_future = None
    tray.backup_action = MagicMock()
    tray.restore_action = MagicMock()
    tray.icon = MagicMock()
    future = MagicMock()
    future.done.return_value = True
    tray.executor = MagicMock()
    tray.executor.submit.return_value = future
    monkeypatch.setattr(service_supervisor.QMessageBox, "information", MagicMock())

    archive = tmp_path / "backup.zip"
    tray._start_backup("backup", archive, tmp_path / "source")
    assert tray.auth_paused
    tray.listener.stop.assert_called_once()
    tray.web.stop.assert_called_once()
    tray.executor.submit.assert_called_once_with(
        service_supervisor.create_backup, tmp_path / "source", archive
    )
    tray._finish_backup()
    assert not tray.auth_paused
    assert tray.backup_future is None
    future.result.assert_called_once()
    assert tray.backup_locations.read().last_backup == str(archive)
    service_supervisor.QMessageBox.information.assert_called_once()


def test_backup_stop_failure_never_starts_backup(reconnect_tray, tmp_path):
    tray = reconnect_tray
    tray.listener.stop.return_value = False
    tray.executor = MagicMock()
    tray._start_backup("backup", tmp_path / "backup.zip", tmp_path)
    tray.executor.submit.assert_not_called()
    assert not tray.auth_paused
    assert tray.listener.restart_blocked
    service_supervisor.QMessageBox.warning.assert_called_once()


def test_restore_refuses_current_transcript_folder(reconnect_tray, tmp_path):
    tray = reconnect_tray
    tray.config = SimpleNamespace(output_directory=str(tmp_path))
    tray.executor = MagicMock()
    tray._start_backup("restore", tmp_path / "backup.zip", tmp_path)
    tray.listener.stop.assert_not_called()
    tray.executor.submit.assert_not_called()
    service_supervisor.QMessageBox.warning.assert_called_once()


def test_backup_tray_actions_choose_paths(monkeypatch, reconnect_tray, tmp_path):
    tray = reconnect_tray
    tray.config = SimpleNamespace(output_directory=str(tmp_path / "source"))
    tray._start_backup = MagicMock()
    archive = tmp_path / "backup.zip"
    restored = tmp_path / "restored"
    backup_folder = tmp_path / "backups"
    backup_folder.mkdir()
    restored.mkdir()
    tray.backup_locations.set_defaults(str(backup_folder), str(restored))
    save = MagicMock(return_value=(str(archive), ""))
    open_file = MagicMock(return_value=(str(archive), ""))
    choose_folder = MagicMock(return_value=str(restored))
    monkeypatch.setattr(service_supervisor.QFileDialog, "getSaveFileName", save)
    monkeypatch.setattr(service_supervisor.QFileDialog, "getOpenFileName", open_file)
    monkeypatch.setattr(service_supervisor.QFileDialog, "getExistingDirectory", choose_folder)
    tray.backup_data()
    tray.restore_data()
    assert tray._start_backup.call_args_list == [
        call("backup", archive, tmp_path / "source"),
        call("restore", archive, restored),
    ]
    assert save.call_args.args[2] == str(backup_folder / "buzz-backup.zip")
    assert open_file.call_args.args[2] == str(backup_folder)
    assert choose_folder.call_args.args[2] == str(restored)


def test_backup_tray_confirms_existing_archive_before_overwrite(
    monkeypatch, reconnect_tray, tmp_path,
):
    tray = reconnect_tray
    tray.config = SimpleNamespace(output_directory=str(tmp_path / "source"))
    tray._start_backup = MagicMock()
    archive = tmp_path / "backup.zip"
    archive.write_bytes(b"existing")
    save = MagicMock(return_value=(str(archive), ""))
    monkeypatch.setattr(service_supervisor.QFileDialog, "getSaveFileName", save)

    service_supervisor.QMessageBox.question.return_value = (
        service_supervisor.QMessageBox.StandardButton.No
    )
    tray.backup_data()
    tray._start_backup.assert_not_called()

    service_supervisor.QMessageBox.question.return_value = (
        service_supervisor.QMessageBox.StandardButton.Yes
    )
    tray.backup_data()
    tray._start_backup.assert_called_once_with(
        "backup", archive, tmp_path / "source", overwrite=True
    )


def test_backup_tray_overwrites_confirmed_archive(
    monkeypatch, reconnect_tray, tmp_path,
):
    from concurrent.futures import Future
    from buzz.backup import restore_backup

    tray = reconnect_tray
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("new backup", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    archive.write_bytes(b"old backup")
    tray.config = SimpleNamespace(output_directory=str(source))
    tray.backup_future = None
    tray.backup_action = MagicMock()
    tray.restore_action = MagicMock()
    tray.icon = MagicMock()

    def submit(operation, *args, **kwargs):
        future = Future()
        future.set_result(operation(*args, **kwargs))
        return future

    tray.executor = MagicMock()
    tray.executor.submit.side_effect = submit
    monkeypatch.setattr(
        service_supervisor.QFileDialog, "getSaveFileName",
        MagicMock(return_value=(str(archive), "")),
    )
    service_supervisor.QMessageBox.question.return_value = (
        service_supervisor.QMessageBox.StandardButton.Yes
    )
    monkeypatch.setattr(service_supervisor.QMessageBox, "information", MagicMock())

    tray.backup_data()
    tray._finish_backup()

    restored = tmp_path / "restored"
    restore_backup(archive, restored)
    assert (restored / "message.txt").read_text(encoding="utf-8") == "new backup"
    assert tray.backup_locations.read().last_backup == str(archive)


def test_missing_default_folder_is_reported(reconnect_tray, tmp_path, monkeypatch):
    tray = reconnect_tray
    tray.backup_locations.set_defaults(str(tmp_path / "missing"), "")
    save = MagicMock()
    monkeypatch.setattr(service_supervisor.QFileDialog, "getSaveFileName", save)
    tray.backup_data()
    save.assert_not_called()
    service_supervisor.QMessageBox.warning.assert_called_once()


def test_cancelled_dialogs_do_not_change_location_history(reconnect_tray, tmp_path, monkeypatch):
    tray = reconnect_tray
    old_archive = tmp_path / "old.zip"
    tray.backup_locations.record_backup(old_archive)
    tray.backup_locations.record_restore(old_archive, tmp_path / "old-restore")
    previous = tray.backup_locations.read()
    tray._start_backup = MagicMock()
    monkeypatch.setattr(service_supervisor.QFileDialog, "getSaveFileName", MagicMock(return_value=("", "")))
    monkeypatch.setattr(
        service_supervisor.QFileDialog, "getOpenFileName", MagicMock(return_value=(str(old_archive), ""))
    )
    monkeypatch.setattr(service_supervisor.QFileDialog, "getExistingDirectory", MagicMock(return_value=""))

    tray.backup_data()
    tray.restore_data()

    tray._start_backup.assert_not_called()
    assert tray.backup_locations.read() == previous


def test_successful_backup_warns_if_location_cannot_be_recorded(reconnect_tray, tmp_path, monkeypatch):
    tray = reconnect_tray
    tray.auth_paused = True
    tray.backup_kind = "backup"
    tray.backup_archive = tmp_path / "backup.zip"
    tray.backup_directory = tmp_path / "source"
    tray.backup_future = MagicMock()
    tray.backup_future.done.return_value = True
    tray.backup_action = MagicMock()
    tray.restore_action = MagicMock()
    monkeypatch.setattr(
        tray.backup_locations, "record_backup", MagicMock(side_effect=OSError("cannot write"))
    )

    tray._finish_backup()

    assert not tray.auth_paused
    assert tray.backup_future is None
    assert "completed, but its location could not be saved" in (
        service_supervisor.QMessageBox.warning.call_args.args[2]
    )


def test_failed_backup_resumes_services_and_reports_error(monkeypatch, reconnect_tray):
    tray = reconnect_tray
    tray.auth_paused = True
    tray.backup_future = MagicMock()
    tray.backup_future.done.return_value = True
    tray.backup_future.result.side_effect = ValueError("Invalid backup")
    tray.backup_action = MagicMock()
    tray.restore_action = MagicMock()
    previous = tray.backup_locations.read()
    tray._finish_backup()
    assert not tray.auth_paused
    assert tray.backup_future is None
    assert "Invalid backup" in service_supervisor.QMessageBox.warning.call_args.args[2]
    assert tray.backup_locations.read() == previous


def test_backup_does_not_read_job_database_while_services_are_paused(monkeypatch, reconnect_tray):
    tray = reconnect_tray
    tray.auth_paused = True
    tray.backup_future = MagicMock()
    tray.backup_future.done.return_value = False
    tray.next_job_check = 0
    job_status = MagicMock()
    monkeypatch.setattr(service_supervisor, "_job_status", job_status)
    tray.tick()
    job_status.assert_not_called()
    tray.listener.tick.assert_not_called()
    tray.web.tick.assert_not_called()


def test_shutdown_kills_unresponsive_gmail_sign_in(reconnect_tray):
    tray = reconnect_tray
    tray.auth_process = MagicMock()
    tray.auth_process.poll.return_value = None
    tray.auth_process.wait.side_effect = [subprocess.TimeoutExpired("sign-in", 3), 0]
    tray.closed = False
    tray.timer = MagicMock()
    tray.executor = MagicMock()
    tray.log_handler = MagicMock()
    tray._remove_watch_status = MagicMock()
    tray.proxy.stop = MagicMock(return_value=True)

    tray.shutdown()

    tray.auth_process.terminate.assert_called_once()
    tray.auth_process.kill.assert_called_once()
    assert tray.auth_process.wait.call_count == 2
    service_supervisor.QMessageBox.warning.assert_not_called()


def test_shutdown_warns_if_gmail_sign_in_cannot_be_stopped(reconnect_tray):
    tray = reconnect_tray
    tray.auth_process = MagicMock()
    tray.auth_process.poll.return_value = None
    tray.auth_process.terminate.side_effect = OSError("cannot stop")
    tray.closed = False
    tray.timer = MagicMock()
    tray.executor = MagicMock()
    tray.log_handler = MagicMock()
    tray._remove_watch_status = MagicMock()
    tray.proxy.stop = MagicMock(return_value=True)

    tray.shutdown()

    assert "Gmail sign-in" in service_supervisor.QMessageBox.warning.call_args.args[2]


def test_health_checks_owned_service_with_authentication():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health/live" and self.headers.get("X-Buzz-Health-Token") == "health-secret":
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
        assert _check_health(process, port, False, "health-secret") == (True, "")
        assert not _check_health(process, port, False, "wrong")[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_health_does_not_send_credentials_to_unowned_port(monkeypatch):
    monkeypatch.setattr(service_supervisor, "_owns_port", lambda process, port: False)

    def unexpected_connection(*args, **kwargs):
        raise AssertionError("Should not connect to another process")

    monkeypatch.setattr(service_supervisor.http.client, "HTTPConnection", unexpected_connection)
    assert not _check_health(SimpleNamespace(pid=1), 8000, False, "secret")[0]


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
