import base64
import hmac

from buzz.webapp import create_app, load_transcripts, parse_transcript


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

    response = client.get("/", headers=_auth_header())

    assert response.status_code == 200
    assert b"Gmail message ID" in response.data
    assert b"1a2752b0d775f8e9" in response.data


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
