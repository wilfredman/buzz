import argparse
import json
import logging
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from platformdirs import user_data_dir

from buzz.service_supervisor import ServiceConfig
from buzz.store.credential_backup import SECRET_NAMES
from buzz.store.keyring_store import get_secret


STARTUP_NAME = "Buzz Service Supervisor"
STARTUP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _startup_command(executable: Path, config_path: Path) -> str:
    return subprocess.list2cmdline(
        [str(executable), "services", "--config", str(config_path)]
    )


def configure_installed_services(
    project_id: str,
    username: str,
    output_directory: Path,
    executable: Path,
    data_directory: Path,
    enable_startup: bool,
    topic: str = "buzz-gmail",
    subscription: str = "buzz-gmail-transcripts",
) -> Path:
    import winreg

    caddy = executable.parent / "caddy.exe"
    if not executable.is_file() or not caddy.is_file():
        raise ValueError("The installed Buzz or Caddy executable was not found")
    missing = [name for name in SECRET_NAMES if not get_secret(name)]
    if missing:
        raise ValueError(f"Missing credentials: {', '.join(missing)}")
    config_path = data_directory / "service-supervisor.json"
    config = ServiceConfig(
        project_id=project_id,
        output_directory=str(output_directory),
        web_username=username,
        topic=topic,
        subscription=subscription,
        caddy_executable=str(caddy),
        caddy_config=str(data_directory / "Caddyfile"),
    )
    config.validate()
    startup = _startup_command(executable, config_path)
    if enable_startup:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY, 0, winreg.KEY_READ) as key:
            try:
                existing, _ = winreg.QueryValueEx(key, STARTUP_NAME)
            except FileNotFoundError:
                existing = None
        if existing and existing != startup:
            raise ValueError(
                "A different Buzz Service Supervisor startup entry already exists"
            )
    data_directory.mkdir(parents=True, exist_ok=True)
    output_directory.mkdir(parents=True, exist_ok=True)
    caddyfile = (
        "{\n\tadmin off\n}\n\nhttps://localhost:8443 {\n"
        "\tbind 127.0.0.1 ::1\n\ttls internal\n"
        "\theader {\n\t\tStrict-Transport-Security \"max-age=300\"\n"
        "\t\tX-Content-Type-Options \"nosniff\"\n"
        "\t\tReferrer-Policy \"strict-origin-when-cross-origin\"\n"
        "\t\tX-Frame-Options \"DENY\"\n\t}\n"
        "\treverse_proxy 127.0.0.1:8000\n}\n"
    )
    caddy_temp = data_directory / "Caddyfile.tmp"
    caddy_temp.write_text(caddyfile, encoding="utf-8")
    caddy_temp.replace(data_directory / "Caddyfile")
    config_temp = data_directory / "service-supervisor.json.tmp"
    config_temp.write_text(json.dumps(asdict(config), indent=2), encoding="utf-8")
    config_temp.replace(config_path)
    if enable_startup:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, STARTUP_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, STARTUP_NAME, 0, winreg.REG_SZ, startup)
    return config_path


def run_service_setup(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="buzz setup-services")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--web-username", required=True)
    parser.add_argument("--output-directory", type=Path, required=True)
    parser.add_argument("--topic", default="buzz-gmail")
    parser.add_argument("--subscription", default="buzz-gmail-transcripts")
    parser.add_argument("--enable-startup", action="store_true")
    parser.add_argument("--start-now", action="store_true")
    args = parser.parse_args(argv)
    try:
        if sys.platform != "win32" or not getattr(sys, "frozen", False):
            raise ValueError("This setup command requires the installed Windows application")
        config_path = configure_installed_services(
            args.project_id, args.web_username, args.output_directory,
            Path(sys.executable), Path(user_data_dir("Buzz")), args.enable_startup,
            args.topic, args.subscription,
        )
        if args.start_now:
            subprocess.Popen(
                [sys.executable, "services", "--config", str(config_path)],
                cwd=str(Path(sys.executable).parent),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except (OSError, ValueError, RuntimeError) as exc:
        logging.exception("Could not configure Buzz services")
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
