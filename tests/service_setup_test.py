import json

import pytest

from buzz import service_setup

winreg = pytest.importorskip("winreg")


@pytest.fixture
def install(tmp_path, monkeypatch):
    executable = tmp_path / "installed" / "Buzz.exe"
    executable.parent.mkdir()
    executable.touch()
    (executable.parent / "caddy.exe").touch()
    monkeypatch.setattr(service_setup, "get_secret", lambda name: "available")
    return executable


def test_setup_writes_user_configuration_and_local_https(install, tmp_path, monkeypatch):
    calls = []

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(winreg, "OpenKey", lambda *args: Key())
    monkeypatch.setattr(
        winreg, "QueryValueEx", lambda *args: (_ for _ in ()).throw(FileNotFoundError())
    )
    monkeypatch.setattr(winreg, "SetValueEx", lambda *args: calls.append(args))
    data = tmp_path / "user-data"
    config_path = service_setup.configure_installed_services(
        "project", "admin", tmp_path / "transcripts", install, data, True
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["project_id"] == "project"
    assert config["output_directory"] == str(tmp_path / "transcripts")
    assert config["caddy_executable"] == str(install.parent / "caddy.exe")
    caddyfile = (data / "Caddyfile").read_text(encoding="utf-8")
    assert "bind 127.0.0.1 ::1" in caddyfile
    assert "tls internal" in caddyfile
    assert "reverse_proxy 127.0.0.1:8000" in caddyfile
    assert calls[0][1] == service_setup.STARTUP_NAME
    assert calls[0][-1] == service_setup._startup_command(install, config_path)


def test_setup_refuses_to_replace_other_startup_entry(install, tmp_path, monkeypatch):
    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(winreg, "OpenKey", lambda *args: Key())
    monkeypatch.setattr(winreg, "QueryValueEx", lambda *args: ("another command", 1))
    data = tmp_path / "user-data"
    with pytest.raises(ValueError, match="different Buzz Service Supervisor"):
        service_setup.configure_installed_services(
            "project", "admin", tmp_path / "transcripts", install, data, True
        )
    assert not data.exists()


def test_setup_requires_existing_credentials(install, tmp_path, monkeypatch):
    monkeypatch.setattr(service_setup, "get_secret", lambda name: "")
    data = tmp_path / "user-data"
    with pytest.raises(ValueError, match="Missing credentials"):
        service_setup.configure_installed_services(
            "project", "admin", tmp_path / "transcripts", install, data, False
        )
    assert not data.exists()
