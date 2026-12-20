import datetime
import os
from tempfile import mkdtemp
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QCommandLineParser
from pytestqt.qtbot import QtBot

from buzz import cli
from buzz.cli import (
    CommandLineError, CommandLineModelType, _add_command_options,
    _add_transcription_tasks, parse_command_line, parse_enum_option,
)
from buzz.model_loader import WhisperModelSize
from buzz.transcriber.transcriber import Task
from buzz.transcriber.transcriber import OutputFormat, TranscriptionOptions
from tests.audio import test_audio_path, test_multibyte_utf8_audio_path


def test_whisper_cpp_is_rejected_by_cli():
    parser = QCommandLineParser()
    options = _add_command_options(parser)
    assert parser.parse(["buzz", "--model-type", "whispercpp"])

    with pytest.raises(CommandLineError, match="Invalid value for --model-type"):
        parse_enum_option(options["model_type"], parser, CommandLineModelType)


def test_gmail_command_resolves_supported_model(monkeypatch):
    parser = MagicMock()
    parser.value.return_value = ""
    monkeypatch.setattr(cli, "parse_enum_option", MagicMock(side_effect=[
        Task.TRANSCRIBE, CommandLineModelType.WHISPER, WhisperModelSize.TINY,
    ]))
    resolve = MagicMock(side_effect=RuntimeError("model lookup reached"))
    monkeypatch.setattr(cli, "_resolve_model", resolve)

    with pytest.raises(RuntimeError, match="model lookup reached"):
        cli._handle_gmail_command(MagicMock(), parser)

    resolve.assert_called_once_with(CommandLineModelType.WHISPER, WhisperModelSize.TINY, "")


def test_add_gmail_tasks_preserves_separate_metadata():
    app = MagicMock()
    received = datetime.datetime(2026, 11, 5, 14, tzinfo=datetime.timezone.utc)
    _add_transcription_tasks(
        app, ["first.mp3", "second.mp3"], "model", TranscriptionOptions(),
        {OutputFormat.TXT}, include_txt_details=True,
        received_datetimes=[received, None],
        voicemail_dates=["November 05, 2026", None],
        voicemail_times=["01:53 PM", None],
        voicemail_priorities=["High", None],
        caller_ids=["416 555-1234", None],
    )
    first = app.add_task.call_args_list[0].args[0].file_transcription_options
    second = app.add_task.call_args_list[1].args[0].file_transcription_options
    assert (first.received_datetime, first.voicemail_date, first.voicemail_time) == (
        received, "November 05, 2026", "01:53 PM",
    )
    assert (second.received_datetime, second.voicemail_date, second.voicemail_time) == (
        None, None, None,
    )
    assert first.voicemail_priority == "High"
    assert second.voicemail_priority is None
    assert first.caller_id == "416 555-1234"
    assert second.caller_id is None


class TestCLI:
    # A batch of more than one file also covers the single file case. The app
    # closes its database when the CLI run finishes, so only one CLI test can
    # run per pytest process.
    @pytest.mark.parametrize(
        "qapp_args",
        [
            pytest.param(
                [
                    "main.py",
                    "add",
                    "--task",
                    "transcribe",
                    "--model-size",
                    "tiny",
                    "--output-directory",
                    mkdtemp(),
                    "--txt",
                    test_audio_path,
                    test_multibyte_utf8_audio_path,
                ],
            )
        ],
        indirect=True,
    )
    def test_cli_multiple_files(self, qapp, qapp_args, qtbot: QtBot):
        """Every file in a batch must be transcribed, not just the first one.
        """
        output_directory = qapp_args[7]

        parse_command_line(qapp)

        def all_outputs_exist():
            outputs = [
                file for file in os.listdir(output_directory) if file.endswith(".txt")
            ]
            assert len(outputs) == 2

        qtbot.wait_until(all_outputs_exist, timeout=5 * 60 * 1000)
