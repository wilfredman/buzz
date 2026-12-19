import datetime
import pathlib

import pytest

from buzz.model_loader import TranscriptionModel
from buzz.transcriber.file_transcriber import write_output, to_timestamp
from buzz.transcriber.transcriber import (
    get_output_file_path,
    OutputFormat,
    Segment,
    Task,
)


class TestToTimestamp:
    def test_to_timestamp(self):
        assert to_timestamp(0) == "00:00:00.000"
        assert to_timestamp(123456789) == "34:17:36.789"


def test_url_output_path_uses_safe_display_name(tmp_path):
    title = "中文 | test?."

    output_path = get_output_file_path(
        file_path=str(tmp_path / "audio.wav"),
        task=Task.TRANSCRIBE,
        language=None,
        model=TranscriptionModel(),
        output_format=OutputFormat.SRT,
        export_file_name_template="{{ input_file_name }}",
        display_name=title,
    )

    assert title == "中文 | test?."
    assert pathlib.Path(output_path).name == "中文 _ test_#.srt"


@pytest.mark.parametrize(
    "output_format,output_text",
    [
        (OutputFormat.TXT, "Bien venue dans "),
        (
            OutputFormat.SRT,
            "1\n00:00:00,040 --> 00:00:00,299\nBien\n\n2\n00:00:00,299 --> 00:00:00,329\nvenue dans\n\n",
        ),
        (
            OutputFormat.VTT,
            "WEBVTT\n\n00:00:00.040 --> 00:00:00.299\nBien\n\n00:00:00.299 --> 00:00:00.329\nvenue dans\n\n",
        ),
    ],
)
def test_write_output(
    tmp_path: pathlib.Path, output_format: OutputFormat, output_text: str
):
    output_file_path = tmp_path / "whisper.txt"
    segments = [Segment(40, 299, "Bien"), Segment(299, 329, "venue dans")]

    write_output(
        path=str(output_file_path), segments=segments, output_format=output_format
    )

    with open(output_file_path, encoding="utf-8") as output_file:
        assert output_text == output_file.read()


def test_write_output_with_txt_details(tmp_path: pathlib.Path):
    output_file_path = tmp_path / "details.txt"
    source_file = tmp_path / "source.mp3"
    source_file.write_bytes(b"audio")
    before_write = datetime.datetime.now().astimezone()
    segments = [
        Segment(
            0,
            5000,
            "The appointment is December 11, 2026 at 3:30 PM. "
            "Call (555) 123-4567.",
        )
    ]

    write_output(
        path=str(output_file_path),
        segments=segments,
        output_format=OutputFormat.TXT,
        source_file=str(source_file),
        include_details=True,
    )

    output = output_file_path.read_text(encoding="utf-8")
    transcribed_date = next(
        line.removeprefix("Transcribed date: ")
        for line in output.splitlines()
        if line.startswith("Transcribed date: ")
    )
    transcribed_datetime = datetime.datetime.fromisoformat(transcribed_date)
    assert transcribed_datetime.tzinfo is not None
    assert abs((transcribed_datetime - before_write).total_seconds()) < 2
    assert "Source file:" in output
    assert "Source created:" in output
    assert "Source modified:" in output
    assert "Extracted date: December 11, 2026" in output
    assert "Extracted time: 3:30 PM" in output
    assert "|  |  | (555) 123-4567 |  |  |" in output


def test_write_output_detects_comma_separated_phone(tmp_path: pathlib.Path):
    output_file_path = tmp_path / "phone.txt"
    segments = [Segment(0, 1000, "The number is 613, 377, 1287.")]

    write_output(
        path=str(output_file_path),
        segments=segments,
        output_format=OutputFormat.TXT,
        include_details=True,
    )

    output = output_file_path.read_text(encoding="utf-8")
    assert "|  |  | 613, 377, 1287 |  |  |" in output


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "Come January the 21st at 10 a.m. Call 4165550123.",
            ("January the 21st", "10 a.m.", "4165550123"),
        ),
        (
            "Come October the 10th, 2027 at 3:30 p.m.",
            ("October the 10th, 2027", "3:30 p.m.", "not detected"),
        ),
        (
            "Wednesday the 16th. Reach me at 647? 2 0 0 5706.",
            ("Wednesday the 16th", "not detected", "647? 2 0 0 5706"),
        ),
        (
            "The reference is 123456789012 and the year is May 2027.",
            ("not detected", "not detected", "not detected"),
        ),
    ],
)
def test_write_output_extracts_common_spoken_formats(tmp_path, text, expected):
    output_file_path = tmp_path / "details.txt"
    write_output(
        path=str(output_file_path),
        segments=[Segment(0, 1000, text)],
        output_format=OutputFormat.TXT,
        include_details=True,
    )

    output = output_file_path.read_text(encoding="utf-8")
    for field, value in zip(("date", "time", "phone"), expected):
        if field == "phone":
            assert f"| {value} |  |  |" in output
        else:
            assert f"Extracted {field}: {value}\n" in output


def test_write_output_includes_email_date(tmp_path: pathlib.Path):
    output_file_path = tmp_path / "email-date.txt"
    segments = [Segment(0, 1000, "A voicemail transcript.")]
    email_datetime = datetime.datetime(
        2026,
        12,
        11,
        10,
        30,
        tzinfo=datetime.timezone(datetime.timedelta(hours=-5)),
    )

    write_output(
        path=str(output_file_path),
        segments=segments,
        output_format=OutputFormat.TXT,
        source_datetime=email_datetime,
        include_details=True,
    )

    output = output_file_path.read_text(encoding="utf-8")
    assert "Email date: 2026-12-11 10:30:00-05:00" in output


def test_write_output_orders_voicemail_metadata(tmp_path: pathlib.Path):
    output_file_path = tmp_path / "voicemail.txt"
    write_output(
        path=str(output_file_path),
        segments=[Segment(0, 1000, "Call me tomorrow at 3 PM at 416-555-0123.")],
        output_format=OutputFormat.TXT,
        include_details=True,
        gmail_message_id="1a2752b0d775f8e9",
        received_datetime=datetime.datetime(
            2026, 11, 5, 14, 0,
            tzinfo=datetime.timezone(datetime.timedelta(hours=-5)),
        ),
        voicemail_date="November 05, 2026",
        voicemail_time="01:53 PM",
        voicemail_priority="High",
        caller_id="416 555-1234",
    )
    output = output_file_path.read_text(encoding="utf-8")
    assert "Priority: High\n" in output
    assert "Caller ID: 416 555-1234\n" in output
    assert (
        "| Voicemail date | Voicemail time | Extracted phone | Received date "
        "| Gmail message ID |"
    ) in output
    assert (
        "| November 05, 2026 | 01:53 PM | 416-555-0123 | "
        "2026-11-05 14:00:00-05:00 | 1a2752b0d775f8e9 |"
    ) in output
    assert "Extracted time: 3 PM\n" in output


def test_write_output_includes_gmail_message_id(tmp_path: pathlib.Path):
    output_file_path = tmp_path / "gmail-message-id.txt"
    segments = [Segment(0, 1000, "A voicemail transcript.")]

    write_output(
        path=str(output_file_path),
        segments=segments,
        output_format=OutputFormat.TXT,
        gmail_message_id="1a2752b0d775f8e9",
        include_details=True,
    )

    output = output_file_path.read_text(encoding="utf-8")
    assert "|  |  | not detected |  | 1a2752b0d775f8e9 |" in output
