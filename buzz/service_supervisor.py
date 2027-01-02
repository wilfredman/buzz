import argparse
import datetime
import http.client
import json
import logging
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
import zipfile
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import psutil
from platformdirs import user_data_dir, user_log_dir
from PyQt6.QtCore import QLockFile, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices, QIcon
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QSystemTrayIcon

from buzz.assets import get_path
from buzz.backup import BackupLocations, BackupPaths, create_backup, restore_backup
from buzz.gmail_engine import GmailEngine
from buzz.locale import _
from buzz.store.keyring_store import get_secret


@dataclass(frozen=True)
class ServiceConfig:
    project_id: str
    output_directory: str
    web_username: str
    topic: str = "buzz-gmail"
    subscription: str = "buzz-gmail-transcripts"
    model_size: str = "small"
    model_engine: str = GmailEngine.WHISPER.value
    web_port: int = 8000
    caddy_executable: str = ""
    caddy_config: str = ""
    https_port: int = 8443
    web_title: str | None = None

    @classmethod
    def load(cls, path: Path) -> "ServiceConfig":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Service configuration must be a JSON object")
        try:
            config = cls(**data)
        except TypeError as exc:
            raise ValueError(f"Invalid service configuration: {exc}") from exc
        config.validate()
        return config

    def validate(self) -> None:
        for name in (
            "project_id", "output_directory", "web_username", "topic",
            "subscription", "model_size",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Service configuration requires {name}")
        if not isinstance(self.model_engine, str) or self.model_engine not in {
            engine.value for engine in GmailEngine
        }:
            raise ValueError("Invalid service configuration model_engine")
        for name in ("web_port", "https_port"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
                raise ValueError(f"Invalid service configuration port: {name}")
        if not isinstance(self.caddy_executable, str) or not isinstance(
            self.caddy_config, str
        ):
            raise ValueError("Caddy paths must be strings")
        if bool(self.caddy_executable) != bool(self.caddy_config):
            raise ValueError("Both Caddy paths must be configured together")
        if self.web_title is not None and (
            not isinstance(self.web_title, str) or not self.web_title.strip()
        ):
            raise ValueError("Service configuration web_title must be a non-empty string")


class ManagedService:
    def __init__(
        self, name: str, command: list[str], cwd: str, env: dict[str, str],
        log_path: Path,
    ) -> None:
        self.name = name
        self.command = command
        self.cwd = cwd
        self.env = env
        self.log_path = log_path
        self.process: subprocess.Popen | None = None
        self.started_at = 0.0
        self.retry_at = 0.0
        self.failures = 0
        self.detail = _("Starting")
        self.attention = False
        self.descendants: dict[int, psutil.Process] = {}
        self.restart_blocked = False

    def tick(self, now: float) -> None:
        if self.restart_blocked:
            return
        if self.process is not None:
            code = self.process.poll()
            if code is None:
                self._remember_descendants()
                if now - self.started_at >= 120:
                    self.failures = 0
                return
            self.process = None
            if not self._stop_descendants():
                self.restart_blocked = True
                self.detail = _("Could not stop; restart blocked")
                self.attention = True
                return
            self._schedule_retry(now, f"exited with code {code}")
        if now >= self.retry_at:
            self.start(now)

    def start(self, now: float) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("ab") as output:
                self.process = subprocess.Popen(
                    self.command,
                    cwd=self.cwd,
                    env=self.env,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        except OSError as exc:
            logging.error("%s could not start: %s", self.name, exc)
            self._schedule_retry(now, str(exc))
            return
        self.started_at = now
        self.descendants.clear()
        self.detail = _("Starting")
        self._remember_descendants()
        logging.info("%s started with PID %s", self.name, self.process.pid)

    def _schedule_retry(self, now: float, reason: str) -> None:
        self.failures += 1
        delay = min(300, 5 * (2 ** min(self.failures - 1, 6)))
        self.retry_at = now + delay
        self.detail = _("Failed; retrying in {seconds} seconds").format(seconds=delay)
        self.attention = True
        logging.error("%s %s; retrying in %s seconds", self.name, reason, delay)

    def restart(self, now: float, reason: str) -> None:
        if not self.stop():
            self.detail = _("Could not stop; restart blocked")
            self.attention = True
            self.restart_blocked = True
            return
        self._schedule_retry(now, reason)

    def _remember_descendants(self) -> None:
        if self.process is None:
            return
        try:
            for pid, child in list(self.descendants.items()):
                if not child.is_running():
                    del self.descendants[pid]
            root = psutil.Process(self.process.pid)
            for child in root.children(recursive=True):
                self.descendants[child.pid] = child
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            logging.error("Could not inspect %s child processes: %s", self.name, exc)
            self.restart_blocked = True
            self.detail = _("Could not inspect process; restart blocked")
            self.attention = True

    def _stop_descendants(self) -> bool:
        try:
            children = [child for child in self.descendants.values() if child.is_running()]
            for child in reversed(children):
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(children, timeout=3)
            for child in alive:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(alive, timeout=3)
            if alive:
                logging.error("Some %s child processes could not be stopped", self.name)
                return False
        except psutil.Error as exc:
            logging.error("Could not stop %s child processes: %s", self.name, exc)
            return False
        self.descendants.clear()
        return True

    def stop(self) -> bool:
        process = self.process
        if process is None:
            return self._stop_descendants()
        if process.poll() is not None:
            self.process = None
            return self._stop_descendants()
        self._remember_descendants()
        try:
            if not self._stop_descendants():
                return False
            process.terminate()
            process.wait(timeout=3)
        except (OSError, psutil.Error, subprocess.TimeoutExpired) as exc:
            logging.error("Could not stop %s: %s", self.name, exc)
            return False
        self.process = None
        return True


def _owns_port(process: subprocess.Popen, port: int) -> bool:
    try:
        root = psutil.Process(process.pid)
        for candidate in [root, *root.children(recursive=True)]:
            try:
                for connection in candidate.net_connections(kind="tcp"):
                    if (
                        connection.status == psutil.CONN_LISTEN
                        and connection.laddr.port == port
                    ):
                        return True
            except psutil.NoSuchProcess:
                continue
    except (OSError, psutil.Error) as exc:
        logging.warning("Could not inspect service port %s: %s", port, exc)
    return False


def _check_health(
    process: subprocess.Popen, port: int, https: bool, health_token: str,
) -> tuple[bool, str]:
    if not _owns_port(process, port):
        return False, "service does not own its listening port"
    connection_type = http.client.HTTPSConnection if https else http.client.HTTPConnection
    connection = connection_type("localhost" if https else "127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", "/health/live", headers={"X-Buzz-Health-Token": health_token})
        response = connection.getresponse()
        data = json.loads(response.read(65536))
        if response.status != 200 or not isinstance(data, dict) or data.get("status") != "ok":
            return False, "health endpoint returned an unexpected response"
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return False, str(exc)
    finally:
        connection.close()
    return True, ""


def _buzz_command() -> tuple[list[str], str]:
    if getattr(sys, "frozen", False):
        return [sys.executable], str(Path(sys.executable).parent)
    uv = shutil.which("uv")
    if not uv and os.name == "nt":
        default_uv = Path.home() / ".local" / "bin" / "uv.exe"
        if default_uv.is_file():
            uv = str(default_uv)
    if not uv:
        raise ValueError("uv was not found on PATH")
    root = Path(__file__).resolve().parent.parent
    return [uv, "run", "--no-sync", "--directory", str(root), "python", "-m", "buzz"], str(root)


def _job_status(output_directory: str) -> tuple[str, bool, bool]:
    path = Path(output_directory) / ".gmail-history.jobs.sqlite3"
    if not path.is_file():
        return _("Not initialized"), False, False
    try:
        with closing(sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1
        )) as db:
            waiting, failed, rate_limited = db.execute(
                "SELECT COALESCE(SUM(status IN ('pending', 'running')), 0), "
                "COALESCE(SUM(status = 'failed'), 0), "
                "COALESCE(SUM(CASE WHEN "
                "lower(COALESCE(last_error, '')) LIKE '%ratelimitexceeded%' OR "
                "lower(COALESCE(last_error, '')) LIKE '%quotaexceeded%' OR "
                "lower(COALESCE(last_error, '')) LIKE '%httperror 429%' "
                "THEN 1 ELSE 0 END), 0) FROM jobs "
                "WHERE status IN ('pending', 'running', 'failed')"
            ).fetchone()
    except sqlite3.Error as exc:
        logging.warning("Could not read Gmail job status: %s", exc)
        return _("Unavailable; see service logs"), True, False
    detail = _("{waiting} queued, {failed} failed").format(
        waiting=waiting, failed=failed
    )
    if rate_limited:
        detail = _("Gmail rate limited; {status}").format(status=detail)
    return detail, bool(failed), bool(rate_limited)


def _watch_status(path: Path | None, running: bool, elapsed: float) -> tuple[str, bool]:
    if path is None:
        return _("Not running"), False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not running:
            return _("Listener stopped; see service logs"), True
        if elapsed >= 60:
            return _("Still checking; see service logs"), True
        return _("Checking"), False
    except (OSError, ValueError) as exc:
        logging.warning("Could not read Gmail watch status: %s", exc)
        return _("Status unavailable; see service logs"), True

    if not isinstance(data, dict):
        logging.warning("Invalid Gmail watch status")
        return _("Status unavailable; see service logs"), True
    state = data.get("state")
    if state == "rate_limited":
        if not running:
            return _("Listener stopped; see service logs"), True
        return _("Gmail rate limited; retrying"), True
    if state == "registered":
        if not running:
            return _("Listener stopped; see service logs"), True
        expiration = data.get("expiration")
        if expiration is not None:
            try:
                if int(expiration) <= int(time.time() * 1000):
                    return _("Watch expired; see service logs"), True
            except (TypeError, ValueError, OverflowError):
                logging.warning("Invalid Gmail watch expiration")
                return _("Status unavailable; see service logs"), True
        last_notification = data.get("last_notification")
        if last_notification is not None:
            if isinstance(last_notification, bool) or not isinstance(last_notification, (int, float)):
                logging.warning("Invalid Gmail notification timestamp")
                return _("Status unavailable; see service logs"), True
            try:
                received = datetime.datetime.fromtimestamp(last_notification).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            except (OSError, ValueError, OverflowError):
                logging.warning("Invalid Gmail notification timestamp")
                return _("Status unavailable; see service logs"), True
            return _("Registered; last notification: {time} (local)").format(time=received), False
        return _("Registered; delivery not verified"), False
    failures = {
        "registration_failed": _("Registration failed"),
        "renewal_failed": _("Renewal failed"),
        "listener_failed": _("Listener failed"),
    }
    if isinstance(state, str) and state in failures:
        error_type = data.get("error_type")
        if not isinstance(error_type, str) or not error_type.isidentifier():
            logging.warning("Invalid Gmail watch error")
            return _("Status unavailable; see service logs"), True
        return _("{failure} ({error}); see service logs").format(
            failure=failures[state], error=error_type
        ), True
    logging.warning("Invalid Gmail watch state")
    return _("Status unavailable; see service logs"), True


class ServiceTray:
    def __init__(self, app: QApplication, config: ServiceConfig, password: str):
        self.app = app
        self.config = config
        self.password = password
        self.log_dir = Path(user_log_dir("Buzz")) / "services"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_handler = logging.FileHandler(self.log_dir / "supervisor.log", encoding="utf-8")
        self.log_handler.setFormatter(logging.Formatter(
            "[%(asctime)s] %(levelname)s %(message)s"
        ))
        logging.getLogger().addHandler(self.log_handler)
        command, cwd = _buzz_command()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env.pop("BUZZ_WEB_PASSWORD", None)
        env["BUZZ_WEB_USERNAME"] = config.web_username
        self.health_token = secrets.token_urlsafe(32)
        web_env = env.copy()
        web_env["BUZZ_WEB_HEALTH_TOKEN"] = self.health_token
        missing = str(Path(user_data_dir("Buzz")) / f"no-credential-file-{uuid.uuid4()}.json")
        self.listener = ManagedService(
            "Gmail listener",
            command + [
                "gmail-listen", "--credentials", missing, "--token", missing,
                "--pubsub-credentials", missing, "--non-interactive",
                "--project-id", config.project_id, "--topic", config.topic,
                "--subscription", config.subscription,
                "--output-directory", config.output_directory,
                "--model-size", config.model_size,
                "--model-engine", config.model_engine,
            ],
            cwd, env.copy(), self.log_dir / "listener.log",
        )
        self.watch_status_path: Path | None = None
        web_command = command + [
            "web", "--directory", config.output_directory,
            "--source-directory", config.output_directory,
            "--port", str(config.web_port),
        ]
        if config.web_title is not None:
            web_command += ["--title", config.web_title]
        self.web = ManagedService(
            "Transcript web server",
            web_command,
            cwd, web_env, self.log_dir / "web.log",
        )
        self.proxy = None
        if config.caddy_executable:
            self.proxy = ManagedService(
                "HTTPS proxy",
                [config.caddy_executable, "run", "--config", config.caddy_config],
                str(Path(config.caddy_config).parent), env, self.log_dir / "https.log",
            )
        self.services = [self.listener, self.web]
        if self.proxy:
            self.services.append(self.proxy)

        self.executor = ThreadPoolExecutor(max_workers=2)
        self.checks: dict[str, tuple[subprocess.Popen, Future[tuple[bool, str]]]] = {}
        # Keep the sign-in process directly owned so shutdown can cancel it.
        self.auth_command = (
            [sys.executable, "gmail-reauthorize"]
            if getattr(sys, "frozen", False)
            else [sys.executable, "-m", "buzz", "gmail-reauthorize"]
        )
        self.auth_cwd = cwd
        self.auth_process: subprocess.Popen | None = None
        self.auth_paused = False
        self.backup_future: Future[None] | None = None
        self.backup_kind = ""
        self.backup_directory: Path | None = None
        self.backup_archive: Path | None = None
        self.backup_locations = BackupLocations()
        self.next_health_check = 0.0
        self.web_failures = 0
        self.last_attention: dict[str, bool] = {}
        self.closed = False
        self.icon = QSystemTrayIcon(QIcon(get_path("assets/buzz.ico")))
        self.menu = QMenu()
        self.actions = {}
        for service in self.services:
            action = self.menu.addAction(service.name)
            action.setEnabled(False)
            self.actions[service.name] = action
        self.watch_action = self.menu.addAction(_("Gmail watch: Checking"))
        self.watch_action.setEnabled(False)
        self.jobs_action = self.menu.addAction(_("Gmail jobs: Not initialized"))
        self.jobs_action.setEnabled(False)
        self.next_job_check = 0.0
        self.jobs_detail = _("Not initialized")
        self.menu.addSeparator()
        self.auth_action = self.menu.addAction(_("Reconnect Gmail"), self.reconnect_gmail)
        self.backup_action = self.menu.addAction(_("Back up data"), self.backup_data)
        self.restore_action = self.menu.addAction(_("Restore data"), self.restore_data)
        self.menu.addAction(_("Open transcript website"), self.open_website)
        self.menu.addAction(_("Open service logs"), self.open_logs)
        self.menu.addSeparator()
        self.menu.addAction(_("Stop services and quit"), self.quit)
        self.icon.setContextMenu(self.menu)
        self.icon.setToolTip(_("Buzz services"))
        self.icon.show()
        self.timer = QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(2000)
        self.app.aboutToQuit.connect(self.shutdown)
        self.tick()

    def tick(self) -> None:
        now = time.monotonic()
        self._finish_gmail_reauthorization()
        self._finish_backup()
        for service in self.services:
            if self.auth_paused and service in (self.listener, self.web):
                continue
            if (
                service is self.listener and service.process is None
                and not service.restart_blocked and now >= service.retry_at
            ):
                self._prepare_watch_status()
            service.tick(now)
        if (
            self.listener.process and not self.listener.restart_blocked
            and self.listener.process.poll() is None
        ):
            self.listener.detail = _("Running")
            self.listener.attention = False
        running = bool(
            self.listener.process and not self.listener.restart_blocked
            and self.listener.process.poll() is None
        )
        if self.auth_paused:
            watch_detail, watch_attention = (
                _("Paused for backup or restore")
                if getattr(self, "backup_future", None) is not None
                else _("Waiting for Gmail sign-in")
            ), False
        else:
            watch_detail, watch_attention = _watch_status(
                self.watch_status_path, running, now - self.listener.started_at
            )
        self.watch_action.setText(_("Gmail watch: {status}").format(status=watch_detail))
        previous = self.last_attention.get("Gmail watch", False)
        if watch_attention and not previous:
            self.icon.showMessage(
                _("Buzz services"), _("Gmail watch: {status}").format(status=watch_detail),
                QSystemTrayIcon.MessageIcon.Warning, 10000,
            )
        self.last_attention["Gmail watch"] = watch_attention
        self._finish_health_checks(now)
        if now >= self.next_job_check and getattr(self, "backup_future", None) is None:
            self.next_job_check = now + 10
            self.jobs_detail, jobs_attention, rate_limited = _job_status(
                self.config.output_directory
            )
            self.jobs_action.setText(f"Gmail jobs: {self.jobs_detail}")
            previous = self.last_attention.get("Gmail jobs", False)
            previous_quota = self.last_attention.get("Gmail quota", False)
            if (rate_limited and not previous_quota) or (
                jobs_attention and not previous and not rate_limited
            ):
                self.icon.showMessage(
                    _("Buzz services"), f"Gmail jobs: {self.jobs_detail}",
                    QSystemTrayIcon.MessageIcon.Warning, 10000,
                )
            self.last_attention["Gmail jobs"] = jobs_attention
            self.last_attention["Gmail quota"] = rate_limited
        if now >= self.next_health_check:
            self.next_health_check = now + 10
            self._start_health_checks()
        for service in self.services:
            detail = service.detail
            self.actions[service.name].setText(f"{service.name}: {detail}")
            previous = self.last_attention.get(service.name, False)
            if service.attention and not previous:
                self.icon.showMessage(
                    _("Buzz services"), f"{service.name}: {detail}",
                    QSystemTrayIcon.MessageIcon.Warning, 10000,
                )
            self.last_attention[service.name] = service.attention
        self.icon.setToolTip("\n".join(
            [f"{service.name}: {service.detail}" for service in self.services]
            + [_("Gmail watch: {status}").format(status=watch_detail)]
            + [f"Gmail jobs: {self.jobs_detail}"]
        ))

    def _prepare_watch_status(self) -> None:
        self._remove_watch_status()
        self.watch_status_path = self.log_dir / f".gmail-watch-{uuid.uuid4()}.json"
        self.listener.env["BUZZ_GMAIL_WATCH_STATUS_FILE"] = str(self.watch_status_path)

    def _remove_watch_status(self) -> None:
        if self.watch_status_path is None:
            return
        for path in (
            self.watch_status_path,
            self.watch_status_path.with_name(f"{self.watch_status_path.name}.tmp"),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logging.exception("Could not remove Gmail watch status file")

    def _start_health_checks(self) -> None:
        if self.web.process and self.web.process.poll() is None and "web" not in self.checks:
            process = self.web.process
            self.checks["web"] = process, self.executor.submit(
                _check_health, process, self.config.web_port, False,
                self.health_token,
            )
        if self.proxy and self.proxy.process and self.proxy.process.poll() is None and "proxy" not in self.checks:
            process = self.proxy.process
            self.checks["proxy"] = process, self.executor.submit(
                _check_health, process, self.config.https_port, True,
                self.health_token,
            )

    def _finish_health_checks(self, now: float) -> None:
        for name, (process, future) in list(self.checks.items()):
            if not future.done():
                continue
            del self.checks[name]
            try:
                ok, reason = future.result()
            except (OSError, ValueError, RuntimeError) as exc:
                ok, reason = False, str(exc)
            service = self.web if name == "web" else self.proxy
            if (
                service is None or service.restart_blocked
                or service.process is not process or process.poll() is not None
            ):
                continue
            if ok:
                service.detail = _("Healthy")
                service.attention = False
                if name == "web":
                    self.web_failures = 0
            elif now - service.started_at >= 30:
                logging.warning("%s health check failed: %s", service.name, reason)
                service.detail = _("Health check failed; see service logs")
                service.attention = True
                if name == "web":
                    self.web_failures += 1
                    if self.web_failures >= 3:
                        self.web_failures = 0
                        service.restart(now, "failed three health checks")

    def open_website(self) -> None:
        url = (
            f"https://localhost:{self.config.https_port}"
            if self.proxy else f"http://127.0.0.1:{self.config.web_port}"
        )
        if not QDesktopServices.openUrl(QUrl(url)):
            self.icon.showMessage(_("Buzz services"), _("Could not open the website."))

    def open_logs(self) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.log_dir))):
            self.icon.showMessage(_("Buzz services"), _("Could not open the log folder."))

    def reconnect_gmail(self) -> None:
        if self.auth_paused:
            return
        answer = QMessageBox.question(
            None, _("Reconnect Gmail"),
            _("The listener and website will pause during Google sign-in. "
              "An active transcription may be interrupted. Continue?"),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        services = (self.listener, self.web)
        if any(service.restart_blocked for service in services):
            QMessageBox.warning(
                None, _("Reconnect Gmail"),
                _("A service could not be stopped previously. Resolve that problem before reconnecting."),
            )
            return
        self.auth_paused = True
        for service in services:
            if not service.stop():
                service.restart_blocked = True
                service.detail = _("Could not stop; restart blocked")
                service.attention = True
                self._resume_after_gmail_sign_in()
                QMessageBox.warning(
                    None, _("Reconnect Gmail"),
                    _("Could not stop {service}; Gmail sign-in was not started.").format(
                        service=service.name
                    ),
                )
                return
            service.detail = _("Waiting for Gmail sign-in")
            service.attention = False
        try:
            self.auth_process = subprocess.Popen(
                self.auth_command, cwd=self.auth_cwd, env=self.listener.env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            logging.error("Could not start Gmail sign-in: %s", exc)
            self._resume_after_gmail_sign_in()
            QMessageBox.warning(
                None, _("Reconnect Gmail"),
                _("Could not start Gmail sign-in. See Buzz logs for details."),
            )
            return
        self.auth_action.setEnabled(False)
        self.icon.showMessage(
            _("Reconnect Gmail"), _("Complete Google sign-in in your browser."),
        )

    def _resume_after_gmail_sign_in(self) -> None:
        self.auth_paused = False
        self.auth_action.setEnabled(True)
        for service in (self.listener, self.web):
            if not service.restart_blocked:
                service.retry_at = 0
                service.failures = 0
        self.web_failures = 0
        self.next_health_check = 0

    def _finish_gmail_reauthorization(self) -> None:
        if self.auth_process is None:
            return
        result = self.auth_process.poll()
        if result is None:
            return
        self.auth_process = None
        self._resume_after_gmail_sign_in()
        if result == 0:
            message = _("Gmail reconnected. Restarting the listener and website.")
        else:
            message = _("Gmail sign-in did not complete. See Buzz logs for details.")
        self.icon.showMessage(_("Reconnect Gmail"), message)

    def _backup_dialog_paths(self) -> BackupPaths | None:
        try:
            return self.backup_locations.read()
        except (OSError, sqlite3.Error) as exc:
            logging.exception("Could not read backup locations")
            QMessageBox.warning(None, _("Buzz backup"), str(exc))
            return None

    def _backup_folder_available(self, folder: str) -> bool:
        if folder and not Path(folder).is_dir():
            QMessageBox.warning(
                None, _("Buzz backup"),
                _("The configured folder is unavailable: {folder}. "
                  "Reconnect the drive or change the location in Settings.").format(folder=folder),
            )
            return False
        return True

    def backup_data(self) -> None:
        if self.auth_paused:
            return
        paths = self._backup_dialog_paths()
        if paths is None or not self._backup_folder_available(paths.backup_folder):
            return
        initial = str(Path(paths.backup_folder) / "buzz-backup.zip") if paths.backup_folder else "buzz-backup.zip"
        archive = QFileDialog.getSaveFileName(
            None, _("Save Buzz backup"), initial, _("ZIP files (*.zip)"),
            options=QFileDialog.Option.DontConfirmOverwrite,
        )[0]
        if archive:
            destination = Path(archive)
            if destination.exists():
                answer = QMessageBox.question(
                    None, _("Buzz backup"),
                    _("The selected backup already exists. Replace it?"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
                self._start_backup(
                    "backup", destination, Path(self.config.output_directory), overwrite=True,
                )
            else:
                self._start_backup("backup", destination, Path(self.config.output_directory))

    def restore_data(self) -> None:
        if self.auth_paused:
            return
        paths = self._backup_dialog_paths()
        if paths is None or not (
            self._backup_folder_available(paths.backup_folder)
            and self._backup_folder_available(paths.restore_folder)
        ):
            return
        archive = QFileDialog.getOpenFileName(
            None, _("Select Buzz backup"), paths.backup_folder, _("ZIP files (*.zip)")
        )[0]
        if not archive:
            return
        directory = QFileDialog.getExistingDirectory(
            None, _("Select an empty restore folder"), paths.restore_folder
        )
        if directory:
            self._start_backup("restore", Path(archive), Path(directory))

    def _start_backup(
        self, kind: str, archive: Path, directory: Path, *, overwrite: bool = False,
    ) -> None:
        if self.auth_paused:
            return
        if kind == "restore":
            current = Path(self.config.output_directory).resolve()
            target = directory.resolve()
            if target.is_relative_to(current) or current.is_relative_to(target):
                QMessageBox.warning(
                    None, _("Restore data"),
                    _("Choose an empty folder outside the current transcript folder."),
                )
                return
        answer = QMessageBox.question(
            None, _("Buzz backup"),
            _("The listener and website will pause; an active transcription may be interrupted. "
              "Stop any other programs using the transcript folder. Backups contain every file "
              "in that folder, are not encrypted, and must be kept on encrypted storage. "
              "Credentials are backed up separately. Continue?"),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        services = (self.listener, self.web)
        if any(service.restart_blocked for service in services):
            QMessageBox.warning(
                None, _("Buzz backup"), _("A service could not be stopped previously."),
            )
            return
        self.auth_paused = True
        for service in services:
            if not service.stop():
                service.restart_blocked = True
                service.detail = _("Could not stop; restart blocked")
                service.attention = True
                self._resume_after_gmail_sign_in()
                QMessageBox.warning(
                    None, _("Buzz backup"),
                    _("Could not stop {service}; no backup or restore was started.").format(
                        service=service.name
                    ),
                )
                return
        try:
            operation = create_backup if kind == "backup" else restore_backup
            arguments = (directory, archive) if kind == "backup" else (archive, directory)
            if kind == "backup" and overwrite:
                self.backup_future = self.executor.submit(operation, *arguments, overwrite=True)
            else:
                self.backup_future = self.executor.submit(operation, *arguments)
        except RuntimeError as exc:
            logging.exception("Could not start backup or restore")
            self._resume_after_gmail_sign_in()
            QMessageBox.warning(None, _("Buzz backup"), str(exc))
            return
        self.backup_kind = kind
        self.backup_directory = directory
        self.backup_archive = archive
        self.auth_action.setEnabled(False)
        self.backup_action.setEnabled(False)
        self.restore_action.setEnabled(False)
        self.icon.showMessage(_("Buzz backup"), _("Backup or restore is running."))

    def _finish_backup(self) -> None:
        future = getattr(self, "backup_future", None)
        if future is None or not future.done():
            return
        self.backup_future = None
        self.backup_action.setEnabled(True)
        self.restore_action.setEnabled(True)
        self._resume_after_gmail_sign_in()
        try:
            future.result()
        except (
            OSError, ValueError, RuntimeError, OverflowError,
            zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error,
        ) as exc:
            logging.exception("Buzz backup or restore failed")
            QMessageBox.warning(None, _("Buzz backup"), str(exc))
            return
        try:
            if self.backup_archive is None or self.backup_directory is None:
                raise ValueError("Completed operation has no recorded paths")
            if self.backup_kind == "backup":
                self.backup_locations.record_backup(self.backup_archive)
            else:
                self.backup_locations.record_restore(self.backup_archive, self.backup_directory)
        except (OSError, sqlite3.Error, ValueError) as exc:
            logging.exception("Backup or restore completed, but its location could not be saved")
            QMessageBox.warning(
                None, _("Buzz backup"),
                _("Backup or restore completed, but its location could not be saved: {error}").format(
                    error=str(exc)
                ),
            )
            return
        if self.backup_kind == "restore":
            QMessageBox.information(
                None, _("Restore complete"),
                _("Data was restored to {directory}. To use it, rerun the installer, "
                  "configure services with this folder, and skip data restore. "
                  "Current services will continue using their existing folder.").format(
                      directory=self.backup_directory
                  ),
            )
        else:
            QMessageBox.information(None, _("Backup complete"), _("Buzz data was backed up."))

    def quit(self) -> None:
        if self.backup_future is not None:
            QMessageBox.warning(
                None, _("Buzz backup"), _("Wait for backup or restore to finish before quitting."),
            )
            return
        answer = QMessageBox.question(
            None, _("Stop Buzz services"),
            _("Stop the listener and web server? An active transcription may be interrupted."),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.shutdown()
        self.app.quit()

    def shutdown(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        failures = []
        if self.auth_process is not None and self.auth_process.poll() is None:
            try:
                self.auth_process.terminate()
                try:
                    self.auth_process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.auth_process.kill()
                    self.auth_process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired) as exc:
                logging.error("Could not stop Gmail sign-in: %s", exc)
                failures.append(_("Gmail sign-in"))
        failures.extend(service.name for service in self.services if not service.stop())
        if failures:
            QMessageBox.warning(
                None, _("Buzz services"),
                _("Could not stop: {services}").format(services=", ".join(failures)),
            )
        self._remove_watch_status()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.icon.hide()
        logging.getLogger().removeHandler(self.log_handler)
        self.log_handler.close()


def run_services(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="buzz services")
    parser.add_argument(
        "--config", type=Path, default=Path(user_data_dir("Buzz")) / "service-supervisor.json"
    )
    args = parser.parse_args(argv)
    app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    try:
        config = ServiceConfig.load(args.config)
        password = get_secret("buzz.web.password")
        if not password:
            raise ValueError("Web password is not available in Credential Manager")
        Path(config.output_directory).mkdir(parents=True, exist_ok=True)
        lock_dir = Path(user_data_dir("Buzz"))
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(lock_dir / "service-supervisor.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise RuntimeError("Buzz services are already supervised for this user")
        tray = ServiceTray(app, config, password)
        app.aboutToQuit.connect(lock.unlock)
        def warn_if_tray_unavailable():
            if not QSystemTrayIcon.isSystemTrayAvailable():
                logging.error("The system tray is unavailable")
                QMessageBox.warning(
                    None, _("Buzz services"),
                    _("The system tray is unavailable; services are running without a tray icon."),
                )
        QTimer.singleShot(60000, warn_if_tray_unavailable)
        try:
            return app.exec()
        finally:
            tray.shutdown()
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        logging.exception("Could not start Buzz service supervisor")
        QMessageBox.critical(None, _("Buzz services"), str(exc))
        return 1
