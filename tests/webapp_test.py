import base64
import datetime
import hmac
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from buzz import webapp
from buzz.gmail import GmailError
from buzz.webapp import create_app, load_transcripts, parse_transcript


@pytest.fixture(autouse=True)
def isolate_transcript_index(tmp_path, monkeypatch):
    cache = tmp_path.parent / f"{tmp_path.name}-cache"
    monkeypatch.setattr(webapp, "user_cache_dir", lambda name: str(cache))


def _auth_header(username="admin", password="secret"):
    value = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {value}"}


def test_load_and_parse_transcript(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Source file: C:\\Voice\\voicemail.mp3\n"
        "Email date: 2026-12-11 10:30:00-05:00\n"
        "Extracted phone: 613, 377, 1287\n\n"
        "Transcript:\n"
        "Please call 613, 377, 1287.",
        encoding="utf-8",
    )

    record = parse_transcript(transcript_path)
    assert record.source_file == "C:\\Voice\\voicemail.mp3"
    assert record.email_date == "2026-12-11 10:30:00-05:00"
    assert record.extracted_phone == "613, 377, 1287"
    assert record.transcript == "Please call 613, 377, 1287."
    assert load_transcripts(str(tmp_path))[0].record_id == record.record_id


def test_index_reuses_unchanged_files_and_tracks_changes(tmp_path, monkeypatch):
    transcript = tmp_path / "voicemail.txt"
    transcript.write_text("First message", encoding="utf-8")
    original_parse = webapp.parse_transcript
    reads = []

    def track_parse(path):
        reads.append(path)
        return original_parse(path)

    monkeypatch.setattr(webapp, "parse_transcript", track_parse)
    client = create_app(str(tmp_path), "admin", "secret").test_client()
    assert client.get("/api/transcripts", headers=_auth_header()).get_json()[0]["transcript"] == (
        "First message"
    )
    assert len(reads) == 1
    assert client.get("/health", headers=_auth_header()).get_json()["transcript_count"] == 1
    assert len(reads) == 1

    before = transcript.stat()
    transcript.write_text("Other message", encoding="utf-8")
    os.utime(transcript, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    added = tmp_path / "nested" / "new.txt"
    added.parent.mkdir()
    added.write_text("Another voicemail", encoding="utf-8")
    results = client.get("/api/transcripts", headers=_auth_header()).get_json()
    assert {record["transcript"] for record in results} == {"Other message", "Another voicemail"}
    assert len(reads) == 3

    removed_id = original_parse(transcript).record_id
    transcript.unlink()
    assert client.get(f"/transcript/{removed_id}", headers=_auth_header()).status_code == 404
    assert client.get("/health", headers=_auth_header()).get_json()["transcript_count"] == 1
    assert len(reads) == 3


def test_index_periodically_rechecks_files_with_unchanged_metadata(tmp_path, monkeypatch):
    transcript = tmp_path / "voicemail.txt"
    transcript.write_text("old", encoding="utf-8")
    index = webapp.TranscriptIndex(str(tmp_path))
    clock = [1000.0]
    monkeypatch.setattr(webapp.time, "monotonic", lambda: clock[0])
    assert index.search("", "", "")[0].transcript == "old"
    signature = index._signature(transcript)
    transcript.write_text("new", encoding="utf-8")
    monkeypatch.setattr(index, "_signature", lambda path: signature)
    assert index.search("", "", "")[0].transcript == "old"
    clock[0] += index.FULL_RESCAN_SECONDS
    assert index.search("", "", "")[0].transcript == "new"


def test_index_rejects_file_changed_during_read(tmp_path, monkeypatch):
    transcript = tmp_path / "voicemail.txt"
    transcript.write_text("old", encoding="utf-8")
    original_parse = webapp.parse_transcript

    def change_during_read(path):
        record = original_parse(path)
        path.write_text("a different length", encoding="utf-8")
        return record

    monkeypatch.setattr(webapp, "parse_transcript", change_during_read)
    index = webapp.TranscriptIndex(str(tmp_path))
    with pytest.raises(webapp.WebAppError, match="changed while being indexed"):
        index.search("", "", "")
    monkeypatch.setattr(webapp, "parse_transcript", original_parse)
    assert index.search("", "", "")[0].transcript == "a different length"


def test_index_handles_concurrent_instances(tmp_path):
    (tmp_path / "voicemail.txt").write_text("Shared transcript", encoding="utf-8")
    indexes = [webapp.TranscriptIndex(str(tmp_path)) for _ in range(3)]
    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(lambda index: index.search("", "", ""), indexes))
    assert [[record.transcript for record in result] for result in results] == [
        ["Shared transcript"], ["Shared transcript"], ["Shared transcript"]
    ]


def test_index_reports_storage_errors(tmp_path, monkeypatch):
    index = webapp.TranscriptIndex(str(tmp_path))

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk unavailable")

    monkeypatch.setattr(webapp.sqlite3, "connect", fail)
    with pytest.raises(webapp.WebAppError, match="disk unavailable"):
        index.search("", "", "")


def test_index_preserves_substring_and_date_search(tmp_path):
    (tmp_path / "voicemail.txt").write_text(
        "Email date: 2026-12-11 10:30:00-05:00\n"
        "Extracted phone: 416-555-0123\n\n"
        "Transcript:\n"
        "RÉSUMÉ 12345.",
        encoding="utf-8",
    )
    index = webapp.TranscriptIndex(str(tmp_path))
    assert len(index.search("ésu", "12-11", "4165550123")) == 1
    assert index.search("ésu", "12-12", "4165550123") == []
    assert index.search("", "", "letters") == []


def test_web_app_requires_auth_and_filters(tmp_path):
    (tmp_path / "voicemail.txt").write_text(
        "Email date: 2026-12-11 10:30:00-05:00\n"
        "Extracted phone: 613, 377, 1287\n\n"
        "Transcript:\n"
        "Please call 613, 377, 1287.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    assert client.get("/").status_code == 401

    response = client.get(
        "/api/transcripts?phone=6133771287", headers=_auth_header()
    )
    assert response.status_code == 200
    assert len(response.get_json()) == 1

    response = client.get(
        "/api/transcripts?phone=5551234567", headers=_auth_header()
    )
    assert response.status_code == 200
    assert response.get_json() == []


def test_web_app_detail_page(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Email date: 2026-12-11 10:30:00-05:00\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get(
        f"/transcript/{record.record_id}", headers=_auth_header()
    )
    assert response.status_code == 200
    assert b"A voicemail transcript." in response.data


def test_web_pages_hide_extracted_date_and_time(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    content = (
        "Email date: 2026-12-11 10:30:00-05:00\n"
        "Extracted date: January 21st\n"
        "Extracted time: 7:42 p.m.\n"
        "Extracted phone: 416-555-0123\n\n"
        "Transcript:\nA voicemail transcript."
    )
    transcript_path.write_text(content, encoding="utf-8")
    record = parse_transcript(transcript_path)
    client = create_app(str(tmp_path), "admin", "secret").test_client()

    for path in ("/?date=2026-12-11", f"/transcript/{record.record_id}"):
        response = client.get(path, headers=_auth_header())
        assert response.status_code == 200
        assert b"Extracted date" not in response.data
        assert b"Extracted time" not in response.data
        assert b"January 21st" not in response.data
        assert b"7:42 p.m." not in response.data
        assert b"416-555-0123" in response.data
        assert b"2026-12-11" in response.data

    data = client.get("/api/transcripts", headers=_auth_header()).get_json()
    assert data[0]["extracted_date"] == "January 21st"
    assert data[0]["extracted_time"] == "7:42 p.m."
    assert transcript_path.read_text(encoding="utf-8") == content


def test_web_app_displays_gmail_message_id(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Gmail message ID: 1a2752b0d775f8e9\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get(
        f"/transcript/{record.record_id}", headers=_auth_header()
    )

    assert response.status_code == 200
    assert b"Gmail message ID" in response.data
    assert b"1a2752b0d775f8e9" in response.data


def test_web_app_main_page_displays_gmail_message_id(tmp_path):
    (tmp_path / "voicemail.txt").write_text(
        "Gmail message ID: 1a2752b0d775f8e9\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get("/?date=undated", headers=_auth_header())

    assert response.status_code == 200
    assert b"Gmail message ID" in response.data
    assert b"1a2752b0d775f8e9" in response.data


def test_web_app_plays_original_gmail_attachment(tmp_path, monkeypatch):
    message_id = "1a2752b0d775f8e9"
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        f"Source file: {tmp_path / (message_id[:12] + '-voicemail.mp3')}\n"
        f"Gmail message ID: {message_id}\n\n"
        "Transcript:\nA voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    service = object()
    monkeypatch.setattr(
        "buzz.webapp.create_gmail_service",
        lambda *, allow_interactive: service if not allow_interactive else None,
    )
    requests = []

    def get_attachment(gmail_service, requested_id, filename):
        requests.append((gmail_service, requested_id, filename))
        return b"original audio"

    monkeypatch.setattr("buzz.webapp.get_message_attachment", get_attachment)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()
    url = f"/transcript/{record.record_id}/attachment"

    assert client.get(url).status_code == 401
    for page in ("/?date=undated", f"/transcript/{record.record_id}"):
        page_data = client.get(page, headers=_auth_header()).data
        assert url.encode() in page_data
        assert b'Download to play' in page_data
        assert b'<audio controls preload="none"' in page_data
    response = client.get(url, headers=_auth_header())

    assert response.status_code == 200
    assert response.data == b"original audio"
    assert 'inline; filename=voicemail.mp3' in response.headers["Content-Disposition"]
    assert response.mimetype == "audio/mpeg"
    assert response.headers["Cache-Control"] == "no-store"
    assert requests == [(service, message_id, "voicemail.mp3")]
    response = client.get(url, headers={**_auth_header(), "Range": "bytes=0-7"})
    assert response.status_code == 206
    assert response.data == b"original"


def test_web_app_attachment_unavailable_without_matching_metadata(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Source file: voicemail.mp3\nGmail message ID: message-123\n\n"
        "Transcript:\nA voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    client = create_app(str(tmp_path), "admin", "secret").test_client()

    assert b"Download to play" not in client.get("/", headers=_auth_header()).data
    response = client.get(
        f"/transcript/{record.record_id}/attachment", headers=_auth_header()
    )
    assert response.status_code == 404


def test_web_app_reports_gmail_attachment_errors(tmp_path, monkeypatch):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        f"Source file: {tmp_path / 'message-123-voicemail.mp3'}\n"
        "Gmail message ID: message-123\n\n"
        "Transcript:\nA voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    client = create_app(str(tmp_path), "admin", "secret").test_client()
    monkeypatch.setattr("buzz.webapp.create_gmail_service", lambda **kwargs: object())
    monkeypatch.setattr(
        "buzz.webapp.get_message_attachment", lambda *args: None
    )
    url = f"/transcript/{record.record_id}/attachment"
    assert client.get(url, headers=_auth_header()).status_code == 404

    def fail(*args):
        raise GmailError("Gmail unavailable")

    monkeypatch.setattr("buzz.webapp.get_message_attachment", fail)
    response = client.get(url, headers=_auth_header())
    assert response.status_code == 502
    assert b"Could not retrieve the original Gmail attachment" in response.data


def test_calendar_defaults_to_today_and_groups_selected_day(tmp_path):
    today = datetime.date.today()
    yesterday = today - datetime.timedelta(days=1)
    for name, date, text in (
        ("today-1", today, "First today"),
        ("today-2", today, "Second today"),
        ("yesterday", yesterday, "Yesterday only"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Email date: {date.isoformat()} 12:00:00-05:00\n\n"
            f"Transcript:\n{text}",
            encoding="utf-8",
        )
    client = create_app(str(tmp_path), "admin", "secret").test_client()

    response = client.get("/", headers=_auth_header())
    assert response.status_code == 200
    assert today.isoformat().encode() in response.data
    assert b"First today" in response.data
    assert b"Second today" in response.data
    assert b"Yesterday only" not in response.data
    assert response.data.count(b"<article>") == 1

    response = client.get(f"/?date={yesterday.isoformat()}", headers=_auth_header())
    assert b"Yesterday only" in response.data
    assert b"First today" not in response.data
    assert b"Second today" not in response.data


def test_calendar_navigation_search_date_priority_and_undated(tmp_path):
    fixtures = {
        "first.txt": (
            "Email date: 2028-02-29 10:00:00-05:00\n"
            "Source created: 2028-03-01 10:00:00\n\n"
            "Transcript:\nFirst match."
        ),
        "second.txt": (
            "Source created: 2028-02-29 16:00:00\n\n"
            "Transcript:\nSecond match."
        ),
        "different-day.txt": (
            "Email date: 2028-03-01 12:00:00-05:00\n\n"
            "Transcript:\nOther day match."
        ),
        "undated.txt": "Transcript without date.",
    }
    for name, content in fixtures.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    client = create_app(str(tmp_path), "admin", "secret").test_client()

    response = client.get(
        "/?date=2028-02-29&q=match&sort=oldest", headers=_auth_header()
    )
    assert response.status_code == 200
    assert b"February 2028" in response.data
    assert b"month=2028-01" in response.data
    assert b"month=2028-03" in response.data
    assert b"2028-02-29, 2 transcripts" in response.data
    assert b"First match." in response.data
    assert b"Second match." in response.data
    assert response.data.index(b"First match.") < response.data.index(b"Second match.")
    assert b"Other day match." not in response.data
    assert b"q=match" in response.data
    assert b"sort=oldest" in response.data

    response = client.get(
        "/?date=2028-02-29&month=2028-03&q=match", headers=_auth_header()
    )
    assert b"March 2028" in response.data
    assert b"First match." in response.data
    assert b"Other day match." not in response.data

    response = client.get("/?date=2028-02-28", headers=_auth_header())
    assert b"No transcripts match this day and these filters." in response.data

    response = client.get("/?date=undated", headers=_auth_header())
    assert b"Transcript without date." in response.data
    assert b"First match." not in response.data


@pytest.mark.parametrize(
    "query", ["date=2028-02-30", "date=20280229", "month=2028-13", "month=2028-2"]
)
def test_calendar_rejects_invalid_date_or_month(tmp_path, query):
    client = create_app(str(tmp_path), "admin", "secret").test_client()
    assert client.get(f"/?{query}", headers=_auth_header()).status_code == 400


def test_calendar_context_survives_detail_and_delete(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Email date: 2028-02-29 10:00:00-05:00\n\nTranscript:\nA message.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()
    context = "date=2028-02-29&month=2028-02&q=message&sort=oldest"
    detail = client.get(
        f"/transcript/{record.record_id}?{context}", headers=_auth_header()
    )
    assert b'date=2028-02-29&amp;month=2028-02&amp;q=message' in detail.data
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete?{context}",
        data={"delete_token": token, "confirm": "DELETE"},
        headers=_auth_header(),
    )
    assert response.status_code == 302
    assert "date=2028-02-29" in response.location
    assert "month=2028-02" in response.location
    assert "q=message" in response.location
    assert "sort=oldest" in response.location


def test_phone_search_falls_back_to_transcript_digits(tmp_path):
    (tmp_path / "voicemail.txt").write_text(
        "Extracted phone: not detected\n\n"
        "Transcript:\n"
        "Should you need to reach me 647? 2 0 0 5706.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get(
        "/api/transcripts?phone=6472005706", headers=_auth_header()
    )

    assert response.status_code == 200
    assert len(response.get_json()) == 1


def test_phone_search_matches_txt_filename(tmp_path):
    (tmp_path / "647-200-5706 Voice File.txt").write_text(
        "Extracted phone: not detected\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get(
        "/api/transcripts?phone=6472005706", headers=_auth_header()
    )

    assert response.status_code == 200
    assert len(response.get_json()) == 1


def test_phone_search_does_not_cross_field_boundaries(tmp_path):
    (tmp_path / "289-264-7564 Voice File.txt").write_text(
        "Source file: C:\\Temp\\289-264-7564 Voice File.mp3\n"
        "Extracted phone: not detected\n\n"
        "Transcript:\n"
        "January the 21st at 10 a.m.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get(
        "/api/transcripts?phone=4321", headers=_auth_header()
    )

    assert response.status_code == 200
    assert response.get_json() == []


def test_web_app_sorts_by_email_timestamp(tmp_path):
    (tmp_path / "older.txt").write_text(
        "Email date: 2026-12-11 10:30:00-05:00\n\n"
        "Transcript:\n"
        "Older.",
        encoding="utf-8",
    )
    (tmp_path / "newer.txt").write_text(
        "Email date: 2026-12-12 10:30:00-05:00\n\n"
        "Transcript:\n"
        "Newer.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    newest = client.get(
        "/api/transcripts?sort=newest", headers=_auth_header()
    )
    oldest = client.get(
        "/api/transcripts?sort=oldest", headers=_auth_header()
    )

    assert newest.status_code == 200
    assert [item["filename"] for item in newest.get_json()] == [
        "newer.txt",
        "older.txt",
    ]
    assert oldest.status_code == 200
    assert [item["filename"] for item in oldest.get_json()] == [
        "older.txt",
        "newer.txt",
    ]


def test_web_app_deletes_txt_and_source_audio(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    source_path = tmp_path / "voicemail.mp3"
    source_path.write_bytes(b"audio")
    transcript_path.write_text(
        f"Source file: {source_path}\n"
        "Email date: 2026-12-11 10:30:00-05:00\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()
    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
        headers=_auth_header(),
    )

    assert response.status_code == 302
    assert not transcript_path.exists()
    assert not source_path.exists()
    with sqlite3.connect(webapp.TranscriptIndex(str(tmp_path)).path) as db:
        assert db.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0] == 0


def test_web_app_rejects_invalid_delete_token(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Email date: 2026-12-11 10:30:00-05:00\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": "invalid", "confirm": "DELETE"},
        headers=_auth_header(),
    )

    assert response.status_code == 400
    assert transcript_path.exists()


def test_web_app_rejects_source_outside_transcript_directory(tmp_path):
    transcript_directory = tmp_path / "transcripts"
    transcript_directory.mkdir()
    source_path = tmp_path / "outside.mp3"
    source_path.write_bytes(b"audio")
    transcript_path = transcript_directory / "voicemail.txt"
    transcript_path.write_text(
        f"Source file: {source_path}\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(transcript_directory), "admin", "secret")
    client = app.test_client()
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
        headers=_auth_header(),
    )

    assert response.status_code == 500
    assert transcript_path.exists()
    assert source_path.read_bytes() == b"audio"


def test_web_app_deletes_transcript_when_external_source_is_missing(tmp_path):
    transcript_directory = tmp_path / "transcripts"
    transcript_directory.mkdir()
    source_path = tmp_path / "removed-temporary-directory" / "voicemail.mp3"
    transcript_path = transcript_directory / "voicemail.txt"
    transcript_path.write_text(
        f"Source file: {source_path}\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(transcript_directory), "admin", "secret")
    client = app.test_client()
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
        headers=_auth_header(),
    )

    assert response.status_code == 302
    assert not transcript_path.exists()


def test_web_app_allows_source_in_separate_trusted_directory(tmp_path):
    transcript_directory = tmp_path / "transcripts"
    source_directory = tmp_path / "audio"
    transcript_directory.mkdir()
    source_directory.mkdir()
    source_path = source_directory / "voicemail.mp3"
    source_path.write_bytes(b"audio")
    transcript_path = transcript_directory / "voicemail.txt"
    transcript_path.write_text(
        f"Source file: {source_path}\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(
        str(transcript_directory),
        "admin",
        "secret",
        source_directory=str(source_directory),
    )
    client = app.test_client()
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
        headers=_auth_header(),
    )

    assert response.status_code == 302
    assert not transcript_path.exists()
    assert not source_path.exists()


def test_web_app_health_endpoint(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()

    response = client.get("/health", headers=_auth_header())

    assert response.status_code == 200
    assert response.get_json()["status"] == "ok"
    assert response.get_json()["memory"]["rss_bytes"] > 0


def test_web_app_queues_exact_gmail_reprocessing(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Gmail message ID: message-123\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"reprocess:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/reprocess",
        data={"reprocess_token": token, "confirm": "REPROCESS"},
        headers=_auth_header(),
    )

    assert response.status_code == 302
    request_files = list(
        (tmp_path / ".gmail-reprocess-requests").glob("*.json")
    )
    assert len(request_files) == 1


def test_web_app_queues_global_gmail_reprocessing(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()
    token = hmac.new(
        app.config["DELETE_SECRET"],
        "reprocess:global".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        "/reprocess",
        data={
            "message_id": "1a2752b0d775f8e9",
            "reprocess_token": token,
            "confirm": "REPROCESS",
        },
        headers=_auth_header(),
    )

    assert response.status_code == 302
    request_files = list(
        (tmp_path / ".gmail-reprocess-requests").glob("*.json")
    )
    assert len(request_files) == 1
