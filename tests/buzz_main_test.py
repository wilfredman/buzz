from unittest.mock import MagicMock

import pytest

from buzz import buzz
from buzz.cli import CommandLineError, parse


@pytest.mark.parametrize("arguments", [
    ["buzz", "add", "audio.wav"],
    ["buzz", "add", "--headless", "audio.wav"],
    ["buzz", "add", "--hide-gui", "audio.wav"],
    ["buzz", "gmail"],
])
def test_transcription_commands_use_headless_application(monkeypatch, tmp_path, arguments):
    from buzz import cli, headless

    app = MagicMock()
    app.run.return_value = 0
    application = MagicMock(return_value=app)
    parse_command_line = MagicMock()
    monkeypatch.setattr(buzz.sys, "argv", arguments)
    monkeypatch.setattr(buzz, "user_log_dir", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(buzz.multiprocessing, "set_start_method", lambda method: None)
    monkeypatch.setattr(headless, "HeadlessApplication", application)
    monkeypatch.setattr(cli, "parse_command_line", parse_command_line)

    with pytest.raises(SystemExit) as exc:
        buzz.main()

    assert exc.value.code == 0
    application.assert_called_once_with(arguments)
    parse_command_line.assert_called_once_with(app)
    app.run.assert_called_once_with()


@pytest.mark.parametrize(("arguments", "message"), [
    ([], "A command is required"),
    (["unknown"], "Unknown command: unknown"),
])
def test_missing_or_unknown_command_is_rejected(arguments, message):
    app = MagicMock()
    parser = MagicMock()
    parser.positionalArguments.return_value = arguments

    with pytest.raises(CommandLineError, match=message):
        parse(app, parser)


def test_service_command_still_dispatches(monkeypatch, tmp_path):
    from buzz import service_supervisor

    run_services = MagicMock(return_value=0)
    monkeypatch.setattr(buzz.sys, "argv", ["buzz", "services", "--config", "config.json"])
    monkeypatch.setattr(buzz, "user_log_dir", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(buzz.multiprocessing, "set_start_method", lambda method: None)
    monkeypatch.setattr(service_supervisor, "run_services", run_services)

    with pytest.raises(SystemExit) as exc:
        buzz.main()

    assert exc.value.code == 0
    run_services.assert_called_once_with(["--config", "config.json"])


def test_gmail_reauthorization_command_dispatches(monkeypatch, tmp_path):
    from buzz import gmail

    reauthorize = MagicMock(return_value=1)
    monkeypatch.setattr(buzz.sys, "argv", ["buzz", "gmail-reauthorize"])
    monkeypatch.setattr(buzz, "user_log_dir", lambda **kwargs: str(tmp_path))
    monkeypatch.setattr(buzz.multiprocessing, "set_start_method", lambda method: None)
    monkeypatch.setattr(gmail, "run_gmail_reauthorization", reauthorize)

    with pytest.raises(SystemExit) as exc:
        buzz.main()

    assert exc.value.code == 1
    reauthorize.assert_called_once_with([])
