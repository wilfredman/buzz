import csv
import datetime
import html
import hmac
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from waitress.server import create_server

from buzz import backup as backup_module, webapp
from buzz.backup import BackupLocations, create_backup, restore_backup
from buzz.call_history import FIELDS, CallHistory
from buzz.gmail import GmailError
from buzz.gmail_job_queue import GmailJobQueue
from buzz.transcript_text import extract_voicemail_names
from buzz.webapp import create_app, load_transcripts, parse_transcript


@pytest.fixture(autouse=True)
def isolate_transcript_index(tmp_path, monkeypatch):
    cache = tmp_path.parent / f"{tmp_path.name}-cache"
    monkeypatch.setattr(webapp, "user_cache_dir", lambda name: str(cache))
    monkeypatch.setattr(backup_module, "user_data_dir", lambda name: str(cache / "data"))


def _logged_in(app):
    client = app.test_client()
    client.get("/login")
    with client.session_transaction() as state:
        csrf = state["login_csrf"]
    response = client.post(
        "/login", data={"username": "admin", "password": "secret", "csrf_token": csrf}
    )
    assert response.status_code == 302
    return client


def _call_csv(*calls):
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDS)
    writer.writeheader()
    for index, call in enumerate(calls, 1):
        row = dict.fromkeys(FIELDS, "")
        row.update({
            "Row": str(index), "Caller": "4165550100",
            "Receiving number": "9055550100", "Calling/Receiving": "Receiving",
            "Start time": "2026-Dec-21 09:00:00 EST",
            "End time": "2026-Dec-21 09:01:00 EST", "Call duration": "00:01:00",
            "Internal/External": "External", "Missed call": "No", "Redirected Call": "No",
        })
        row.update(call)
        writer.writerow(row)
    return output.getvalue().encode()


def test_call_import_preserves_duplicates_merges_overlaps_and_is_atomic(tmp_path):
    store = CallHistory(str(tmp_path))
    one = {"Caller": "4165550101"}
    two = {"Caller": "4165550102"}
    assert store.import_csv(_call_csv(one, one, two)) == (3, 3)
    assert store.import_csv(_call_csv(two, one, one)) == (0, 3)
    assert store.import_csv(_call_csv(one, one, one)) == (1, 3)
    assert len(store.search("+1 (416) 555-0101")) == 3
    with pytest.raises(ValueError, match="CSV row"):
        store.import_csv(_call_csv({"Caller": "4165550103"}, {"Start time": "bad"}))
    assert store.search("4165550103") == []
    with pytest.raises(ValueError, match="Bell Detailed"):
        store.import_csv(b"invalid,header\none,two\n")
    assert store.summary()[0] == 4


def test_storage_metrics_counts_records_and_preserves_navigation(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    assert app.test_client().get("/metrics").status_code == 302
    client = _logged_in(app)
    page = client.get("/?date=2026-11-05&sort=oldest").get_data(as_text=True)
    assert page.index(">Metrics</a>") < page.index(">Settings</a>")
    link = re.search(r'href="([^"]+)">Metrics</a>', page)
    assert link is not None
    metrics_url = html.unescape(link.group(1))

    def metric(page, label):
        match = re.search(rf"<dt>{label}</dt>\s*<dd>([^<]+)</dd>", page)
        assert match is not None
        return match.group(1)

    empty = client.get(metrics_url).get_data(as_text=True)
    assert re.findall(r"<dt>([^<]+)</dt>", empty) == [
        "Total CDR records", "CDR database size", "Connections",
    ]
    assert metric(empty, "Total CDR records") == "0"
    back = re.search(r'href="([^"]+)">← Back to messages</a>', empty)
    assert back is not None
    back_args = parse_qs(urlsplit(html.unescape(back.group(1))).query)
    assert back_args["date"] == ["2026-11-05"]
    assert back_args["month"] == ["2026-11"]
    assert back_args["sort"] == ["oldest"]
    (tmp_path / "first.txt").write_text("Transcript:\nFirst.", encoding="utf-8")
    (tmp_path / "second.txt").write_text("Transcript:\nSecond.", encoding="utf-8")
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100"})
    incoming = {"Calling/Receiving": "Receiving"}
    outgoing = {"Calling/Receiving": "Calling"}
    contents = _call_csv(incoming, incoming, outgoing)
    store.import_csv(contents)
    store.import_csv(contents)
    result = client.get(metrics_url).get_data(as_text=True)
    assert re.findall(r"<dt>([^<]+)</dt>", result) == [
        "Total CDR records", "CDR database size", "Connections",
    ]
    assert metric(result, "Total CDR records") == "3"
    assert f"{store.path.stat().st_size:,} bytes" in result
    assert "combined into possible transfers" in result


def test_metrics_counts_live_message_connections(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret", max_live_pages=2)
    client = _logged_in(app)
    responses = []
    try:
        def count():
            page = client.get("/metrics").get_data(as_text=True)
            match = re.search(r"<dt>Connections</dt>\s*<dd>([^<]+)</dd>", page)
            assert match is not None
            return match.group(1)

        assert count() == "0 of 2"
        responses.append(client.get("/api/message-events", buffered=False))
        assert responses[-1].status_code == 200
        assert count() == "1 of 2"
        responses.append(client.get("/api/message-events", buffered=False))
        assert responses[-1].status_code == 200
        assert count() == "2 of 2"
        assert client.get("/api/message-events").status_code == 503
        assert count() == "2 of 2"
        responses.pop().close()
        assert count() == "1 of 2"
    finally:
        for response in responses:
            response.close()
        app.extensions["transcript_events"].close()


def test_metrics_lists_live_connection_details(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret", max_live_pages=2)
    client = _logged_in(app)
    responses = []
    try:
        assert "No live message connections are currently counted." in (
            client.get("/metrics").get_data(as_text=True)
        )
        responses.append(client.get(
            "/api/message-events", buffered=False,
            environ_overrides={"REMOTE_ADDR": "192.0.2.1"},
            headers={"User-Agent": "Browser <one>", "X-Forwarded-For": "192.0.2.99"},
        ))
        responses.append(client.get(
            "/api/message-events", buffered=False,
            environ_overrides={"REMOTE_ADDR": "192.0.2.2"},
            headers={"User-Agent": "Browser two"},
        ))
        assert all(response.status_code == 200 for response in responses)
        page = client.get("/metrics").get_data(as_text=True)
        rows = re.findall(r"<tr>\s*<td>(.*?)</td>\s*<td><time datetime=\"([^\"]+)\">"
                          r"[^<]+</time></td>\s*<td>(.*?)</td>\s*</tr>", page)
        assert len(rows) == 2
        assert [(row[0], row[2]) for row in rows] == [
            ("192.0.2.1", "Browser &lt;one&gt;"),
            ("192.0.2.2", "Browser two"),
        ]
        assert all(datetime.datetime.fromisoformat(row[1]).tzinfo is not None for row in rows)
        assert "192.0.2.99" not in page
        responses.pop(0).close()
        page = client.get("/metrics").get_data(as_text=True)
        assert "192.0.2.1" not in page
        assert "192.0.2.2" in page
    finally:
        for response in responses:
            response.close()
        app.extensions["transcript_events"].close()


def test_insights_counts_transcripts_before_activation(tmp_path):
    transcripts = {
        "before": "Voicemail date: April 26, 2026\nReceived date: 2026-04-28 09:00:00",
        "activation": "Voicemail date: April 27, 2026\nVoicemail time: 12:01 AM",
        "after": "Voicemail date: April 28, 2026",
        "received": "Received date: 2026-04-25 09:00:00",
        "email": "Email date: 2026-04-24 09:00:00",
        "source": "Source created: 2026-04-23 09:00:00",
        "undated": "",
    }
    for name, metadata in transcripts.items():
        (tmp_path / f"{name}.txt").write_text(
            f"{metadata}\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    url = "/insights?from_date=1900-01-01&to_date=2026-04-26"
    page = client.get(url).get_data(as_text=True)
    assert re.search(r"Transcribed voicemails:\s*<strong>4</strong>", page)
    assert "Undated transcripts are excluded." in page

    (tmp_path / "after.txt").write_text(
        "Voicemail date: April 22, 2026\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    page = client.get(url).get_data(as_text=True)
    assert re.search(r"Transcribed voicemails:\s*<strong>5</strong>", page)


def test_voicemail_call_metrics_are_separate_from_transcripts(tmp_path):
    store = CallHistory(str(tmp_path))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    (tmp_path / "message.txt").write_text(
        "Voicemail date: November 05, 2026\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    voicemail = {
        "Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
        "Start time": "2026-Apr-26 23:57:00 EDT", "End time": "2026-Apr-26 23:59:00 EDT",
    }
    store.import_csv(_call_csv(
        voicemail,
        {**voicemail, "Caller": "+1 (905) 555-0100", "Receiving number": " Voicemail ",
         "Start time": "2026-Apr-26 23:58:00 EDT"},
        {**voicemail, "Caller": "9055550101"},
        {**voicemail, "Start time": "2026-Apr-27 00:00:00 EDT",
         "End time": "2026-Apr-27 00:01:00 EDT"},
        {**voicemail, "Calling/Receiving": "Receiving"},
        {**voicemail, "Receiving number": "Voicemail box"},
    ))
    assert store.voicemail_call_metrics(None) == (3, None)
    page = client.get("/insights?from_date=2026-04-26&to_date=2026-11-05").get_data(as_text=True)
    assert re.search(r"Transcribed voicemails:\s*<strong>1</strong>", page)
    assert re.search(r'<div class="card-label">To voicemail</div>\s*'
                     r'<span class="card-number">3</span>', page)
    store.save_business_lines(
        {"Autoattendant": "9055550100"},
        {"number": "9055550100", "activation_date": "2026-04-27"},
    )
    assert store.voicemail_call_metrics("2026-04-27") == (3, 2)
    page = client.get("/insights?from_date=2026-04-26&to_date=2026-04-26").get_data(as_text=True)
    assert re.search(r'<div class="card-label">To voicemail</div>\s*'
                     r'<span class="card-number">2</span>', page)
    assert "a message was left" in page


def test_insights_estimates_missed_calls_and_voicemail_routes(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550102", "activation_date": "2026-04-27"},
    )
    store.import_csv(_call_csv(
        {"Receiving number": "9055550102", "Missed call": "Yes",
         "Start time": "2026-Feb-02 09:00:00 EST", "End time": "2026-Feb-02 09:01:00 EST"},
        {"Caller": "9055550102", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Feb-02 09:00:00 EST", "End time": "2026-Feb-02 09:02:00 EST"},
        {"Receiving number": "9055550100", "Start time": "2026-Dec-21 09:00:00 EST",
         "End time": "2026-Dec-21 09:02:00 EST"},
        {"Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 09:01:00 EST", "End time": "2026-Dec-21 09:02:00 EST"},
        {"Receiving number": "9055550101", "Missed call": "Yes",
         "Start time": "2026-Dec-21 10:00:00 EST", "End time": "2026-Dec-21 10:01:00 EST"},
        {"Receiving number": "9055550101", "Missed call": "Yes",
         "Start time": "2026-Dec-21 10:00:30 EST", "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 10:00:00 EST", "End time": "2026-Dec-21 10:02:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 11:00:00 EST", "End time": "2026-Dec-21 11:02:00 EST"},
        {"Caller": "4165550101", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 12:00:00 EST", "End time": "2026-Dec-21 12:01:00 EST"},
        {"Caller": "4165550102", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 12:00:00 EST", "End time": "2026-Dec-21 12:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 12:00:00 EST", "End time": "2026-Dec-21 12:02:00 EST"},
        {"Receiving number": "9055550101", "Missed call": "Yes",
         "Start time": "2026-Dec-21 13:00:00 EST", "End time": "2026-Dec-21 13:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 13:00:00 EST", "End time": "2026-Dec-21 13:02:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 13:00:00 EST", "End time": "2026-Dec-21 13:03:00 EST"},
        {"Receiving number": "9055550101", "Missed call": "Yes",
         "Start time": "2026-Dec-21 23:59:00 EST", "End time": "2026-Dec-22 00:02:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-22 00:00:00 EST", "End time": "2026-Dec-22 00:02:00 EST"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    def counts(page):
        labels = ("Missed calls", "Autoattendant → voicemail", "Unclassified voicemail calls")
        return {
            label: re.search(rf">{label}</span>\s*<strong>([^<]+)", page).group(1).strip()
            for label in labels
        }

    assert counts(client.get(
        "/insights?from_date=2026-02-02&to_date=2026-02-02"
    ).get_data(as_text=True)) == dict(zip(
        ("Missed calls", "Autoattendant → voicemail", "Unclassified voicemail calls"),
        ("1", "0", "0"),
    ))
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert list(counts(page).values()) == ["0", "1", "4"]
    assert "may include voicemail access" in " ".join(page.split())
    next_day = client.get(
        "/insights?from_date=2026-12-22&to_date=2026-12-22"
    ).get_data(as_text=True)
    assert list(counts(next_day).values()) == ["0", "0", "0"]
    store.save_business_lines({"Fax": "9055550103"}, {})
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert list(counts(page).values()) == ["Not configured", "Not configured", "6"]


def test_call_distribution_counts_each_route_once(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101", "Fax": "9055550103"},
        {"number": "9055550102", "activation_date": "2026-12-20"},
    )
    root = {"Caller": "4165550100", "Receiving number": "9055550100"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    voicemail = {"Receiving number": "voicemail", "Calling/Receiving": "Calling"}
    records = []
    for hour, duration in [(10, "00:00:30"), (11, "00:00:00"), (12, "00:00:30"), (13, "")]:
        start = f"2026-Dec-21 {hour}:00:00 EST"
        leg_start = f"2026-Dec-21 {hour}:00:10 EST"
        end = f"2026-Dec-21 {hour}:01:00 EST"
        records.extend([
            {**root, "Start time": start, "End time": end},
            {**transfer, "Start time": leg_start, "End time": end, "Call duration": duration},
            {"Caller": root["Caller"], "Receiving number": transfer["Receiving number"],
             "Start time": leg_start, "End time": end},
        ])
        if hour == 12:
            records.append({**voicemail, "Caller": "9055550101",
                            "Start time": leg_start, "End time": end})
    records.extend([
        root,
        {**root, "Start time": "2026-Dec-21 14:00:00 EST",
         "End time": "2026-Dec-21 14:01:00 EST"},
        {**voicemail, "Caller": "9055550100", "Start time": "2026-Dec-21 14:00:30 EST",
         "End time": "2026-Dec-21 14:01:00 EST"},
        {"Receiving number": "9055550103", "Start time": "2026-Dec-21 15:00:00 EST",
         "End time": "2026-Dec-21 15:01:00 EST"},
        {"Receiving number": "9055550102", "Start time": "2026-Dec-19 15:00:00 EST",
         "End time": "2026-Dec-19 15:01:00 EST"},
        {"Receiving number": "9055550104", "Start time": "2026-Dec-21 16:00:00 EST",
         "End time": "2026-Dec-21 16:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 17:00:00 EST",
         "End time": "2026-Dec-21 17:01:00 EST"},
        {"Caller": "9055550103", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 18:00:00 EST",
         "End time": "2026-Dec-21 18:01:00 EST"},
        {"Caller": "9055550103", "Receiving number": "4165550103",
         "Calling/Receiving": "Receiving", "Start time": "2026-Dec-21 18:00:00 EST",
         "End time": "2026-Dec-21 18:01:00 EST"},
        {"Caller": "9055550102", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-19 18:00:00 EST",
         "End time": "2026-Dec-19 18:01:00 EST"},
        {"Caller": "9055550102", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 18:10:00 EST",
         "End time": "2026-Dec-21 18:11:00 EST"},
        {**root, "Start time": "2026-Dec-21 19:00:00 EST",
         "End time": "2026-Dec-21 19:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 19:00:10 EST",
         "End time": "2026-Dec-21 19:01:00 EST", "Call duration": "00:00:00"},
        {**transfer, "Start time": "2026-Dec-21 19:00:10 EST",
         "End time": "2026-Dec-21 19:01:00 EST", "Call duration": "00:00:30"},
    ])
    store.import_csv(_call_csv(*records))
    result = store.call_distribution("2026-12-19", "2026-12-21")
    assert result.counts == {
        "Outgoing · receptionist": 2,
        "Outgoing · fax line": 1,
        "Outgoing · other or unconfigured": 1,
        "Autoattendant only": 1,
        "Autoattendant → voicemail": 1,
        "Receptionist Answered call (Positive duration)": 2,
        "Receptionist · missed without matched voicemail": 1,
        "Receptionist → voicemail": 1,
        "Receptionist · outcome unknown": 2,
        "Incoming · route unknown": 0,
        "Incoming · fax line": 1,
        "Incoming · other or unconfigured": 1,
    }
    assert result.unmatched_transfers == result.unmatched_voicemails == 0
    page = _logged_in(create_app(str(tmp_path), "admin", "secret")).get(
        "/insights?from_date=2026-12-19&to_date=2026-12-21"
    ).get_data(as_text=True)
    incoming_panel = page.split("<h2>Incoming calls</h2>", 1)[1].split("</section>", 1)[0]
    assert re.search(r'Total incoming calls:\s*<strong>10</strong>', incoming_panel)
    assert 'aria-label="10 displayed incoming calls in the pie chart"' in incoming_panel
    assert re.search(r'Receptionist Missed Calls -&gt; voicemail</span>\s*'
                     r'<span class="legend-value">1<small>10\.0%', incoming_panel)
    for label in ("Incoming · route unknown", "Incoming · fax line",
                  "Incoming · other or unconfigured"):
        assert label in incoming_panel
        assert label not in page.split("<summary>Other statistics and trends</summary>", 1)[1]
    assert re.search(r'Incoming · fax line</span>\s*'
                     r'<span class="legend-value">1<small>10\.0%', incoming_panel)
    assert re.search(r'Incoming · other or unconfigured</span>\s*'
                     r'<span class="legend-value">1<small>10\.0%', incoming_panel)
    assert '#b18bd8 80.0000% 90.0000%' in incoming_panel
    assert '#9eacb8 90.0000% 100.0000%' in incoming_panel
    outgoing_panel = page.split("<h2>Outgoing calls</h2>", 1)[1].split("</section>", 1)[0]
    assert 'Total outgoing calls: <strong>4</strong>' in outgoing_panel
    assert 'aria-label="4 displayed outgoing calls in the pie chart"' in outgoing_panel
    assert re.search(r'Outgoing · receptionist</span>\s*'
                     r'<span class="legend-value">2<small>50\.0%', outgoing_panel)
    assert re.search(r'Outgoing · fax line</span>\s*'
                     r'<span class="legend-value">1<small>25\.0%', outgoing_panel)
    assert re.search(r'Outgoing · other or unconfigured</span>\s*'
                     r'<span class="legend-value">1<small>25\.0%', outgoing_panel)
    assert '#9eacb8 75.0000% 100.0000%' in outgoing_panel
    assert "Outgoing · other or unconfigured" not in page.split(
        "<summary>Other statistics and trends</summary>", 1
    )[1]


def test_call_distribution_combines_receptionist_outcomes_across_activation(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550100", "activation_date": "2026-12-20"},
    )
    records = []
    for day, line in [(19, "9055550100"), (21, "9055550101")]:
        for hour, duration in [(9, "00:00:30"), (10, "00:00:00"),
                               (11, "00:00:30"), (12, "")]:
            start = f"2026-Dec-{day} {hour:02d}:00:00 EST"
            end = f"2026-Dec-{day} {hour:02d}:01:00 EST"
            records.append({"Receiving number": "9055550100", "Start time": start,
                            "End time": end, "Call duration": duration})
            if day == 21:
                records.append({"Caller": "9055550100", "Receiving number": line,
                                "Calling/Receiving": "Calling", "Start time": start,
                                "End time": end, "Call duration": duration})
                records.append({"Receiving number": line, "Start time": start,
                                "End time": end, "Call duration": duration})
            if hour == 11:
                records.append({"Caller": line, "Receiving number": "voicemail",
                                "Calling/Receiving": "Calling", "Start time": start,
                                "End time": end})
    records.append({"Receiving number": "9055550101",
                    "Start time": "2026-Dec-21 13:00:00 EST",
                    "End time": "2026-Dec-21 13:01:00 EST"})
    store.import_csv(_call_csv(*records))
    counts = store.call_distribution("2026-12-19", "2026-12-21").counts
    assert counts["Receptionist Answered call (Positive duration)"] == 3
    assert counts["Receptionist · missed without matched voicemail"] == 2
    assert counts["Receptionist → voicemail"] == 2
    assert counts["Receptionist · outcome unknown"] == 2
    assert sum(counts.values()) == 9
    for day, expected_answered in (("2026-12-19", 1), ("2026-12-21", 2)):
        day_counts = store.call_distribution(day, day).counts
        assert day_counts["Receptionist Answered call (Positive duration)"] == expected_answered
        assert day_counts["Receptionist → voicemail"] == 1
    page = _logged_in(create_app(str(tmp_path), "admin", "secret")).get(
        "/insights?from_date=2026-12-19&to_date=2026-12-21"
    ).get_data(as_text=True)
    incoming_panel = page.split("<h2>Incoming calls</h2>", 1)[1].split("</section>", 1)[0]
    assert re.search(r'Receptionist Answered call \(Positive duration\)</span>\s*'
                     r'<span class="legend-value">3<small>33\.3%', incoming_panel)
    assert re.search(r'Receptionist Missed Calls -&gt; voicemail</span>\s*'
                     r'<span class="legend-value">2<small>22\.2%', incoming_panel)
    assert re.search(
        r'Receptionist Answered call \(Positive duration\)</span>.*?'
        r'Receptionist Missed Calls -&gt; voicemail</span>.*?'
        r'Receptionist No Answer No Voicemail</span>',
        incoming_panel, re.DOTALL,
    )


def test_call_distribution_keeps_ambiguous_historical_voicemail_unknown(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Fax": "9055550103"}, {"number": "9055550100", "activation_date": "2026-12-20"}
    )
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Start time": "2026-Dec-19 10:00:00 EST",
         "End time": "2026-Dec-19 10:01:00 EST"},
        {"Caller": "4165550102", "Start time": "2026-Dec-19 10:00:00 EST",
         "End time": "2026-Dec-19 10:02:00 EST"},
        {"Caller": "9055550100", "Receiving number": "voicemail",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-19 10:00:00 EST",
         "End time": "2026-Dec-19 10:03:00 EST"},
    ))
    result = store.call_distribution("2026-12-19", "2026-12-19")
    assert result.counts["Receptionist · outcome unknown"] == 2
    assert result.counts["Receptionist Answered call (Positive duration)"] == 0
    assert result.unmatched_voicemails == 1
    page = _logged_in(create_app(str(tmp_path), "admin", "secret")).get(
        "/insights?from_date=2026-12-19&to_date=2026-12-19"
    ).get_data(as_text=True)
    assert re.search(r'Receptionist · outcome unknown</span>\s*'
                     r'<span class="legend-value">2<small>100\.0%', page)


def test_call_distribution_counts_previous_line_outgoing_before_activation(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550100", "activation_date": "2026-12-20"},
    )
    store.import_csv(_call_csv(
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-19 09:00:00 EST",
         "End time": "2026-Dec-19 09:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:00:00 EST",
         "End time": "2026-Dec-21 09:01:00 EST"},
    ))
    result = store.call_distribution("2026-12-19", "2026-12-21")
    assert result.counts["Outgoing · receptionist"] == 1
    assert result.counts["Outgoing · other or unconfigured"] == 0
    assert result.unmatched_transfers == 1


def test_call_distribution_leaves_ambiguous_voicemail_outcomes_unknown(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    root = {"Receiving number": "9055550100", "Start time": "2026-Dec-21 10:00:00 EST"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 10:00:20 EST"}
    store.import_csv(_call_csv(
        {**root, "Caller": "4165550101", "End time": "2026-Dec-21 10:01:00 EST"},
        {**transfer, "End time": "2026-Dec-21 10:01:00 EST"},
        {**root, "Caller": "4165550102", "End time": "2026-Dec-21 10:02:00 EST"},
        {**transfer, "End time": "2026-Dec-21 10:02:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 10:00:20 EST", "End time": "2026-Dec-21 10:03:00 EST"},
    ))
    result = store.call_distribution("2026-12-21", "2026-12-21")
    assert result.counts["Receptionist · outcome unknown"] == 2
    assert result.counts["Receptionist Answered call (Positive duration)"] == 0
    assert result.unmatched_voicemails == 1


def test_call_distribution_uses_incoming_date_and_does_not_guess_ambiguous_routes(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Start time": "2026-Dec-21 23:59:00 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:10 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:10 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "4165550102", "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "4165550103", "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 10:00:20 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
    ))
    first = store.call_distribution("2026-12-21", "2026-12-21")
    second = store.call_distribution("2026-12-22", "2026-12-22")
    assert first.counts["Receptionist → voicemail"] == 1
    assert first.counts["Incoming · route unknown"] == 2
    assert first.unmatched_transfers == 1
    assert sum(second.counts.values()) == 0

    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert '<h2>Incoming calls</h2>' in page
    assert '<h2>Outgoing calls</h2>' in page
    assert re.search(r'Total incoming calls:\s*<strong>3</strong>', page)
    assert 'aria-label="3 displayed incoming calls in the pie chart"' in page
    incoming_panel = page.split("<h2>Incoming calls</h2>", 1)[1].split("</section>", 1)[0]
    assert re.search(r'Incoming · route unknown</span>\s*'
                     r'<span class="legend-value">2<small>66\.7%', incoming_panel)
    assert '#f7c77f 33.3333% 100.0000%' in incoming_panel
    assert re.search(r'Receptionist Missed Calls -&gt; voicemail</span>\s*'
                     r'<span class="legend-value">1<small>33\.3%', incoming_panel)
    assert "Missed receptionist calls: 1" in " ".join(page.split())
    assert "positive duration does not confirm" in " ".join(page.split())


def test_call_distribution_marks_unconfigured_routes(tmp_path):
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv({}))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert re.search(r'Autoattendant only</span>\s*<span class="legend-value">\s*Not configured', page)
    assert re.search(r'Incoming · other or unconfigured</span>\s*'
                     r'<span class="legend-value">1<small>100\.0%', page)
    assert re.search(r'Incoming · fax line</span>\s*'
                     r'<span class="legend-value">Not configured', page)
    assert re.search(r'Outgoing · receptionist</span>\s*'
                     r'<span class="legend-value">Not configured', page)
    assert re.search(r'Outgoing · fax line</span>\s*'
                     r'<span class="legend-value">Not configured', page)


def test_outgoing_chart_marks_previous_line_only_as_partial(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Fax": "9055550103"},
        {"number": "9055550102", "activation_date": "2026-12-20"},
    )
    store.import_csv(_call_csv(
        {"Caller": "9055550102", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-19 18:00:00 EST",
         "End time": "2026-Dec-19 18:01:00 EST"},
    ))
    page = _logged_in(create_app(str(tmp_path), "admin", "secret")).get(
        "/insights?from_date=2026-12-19&to_date=2026-12-21"
    ).get_data(as_text=True)
    assert re.search(r'Outgoing · receptionist</span>\s*'
                     r'<span class="legend-value">1<small>100\.0% · partial', page)


def test_insights_receptionist_transfer_outcomes_use_incoming_date(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550102", "activation_date": "2026-12-20"},
    )
    root = {"Caller": "4165550100", "Receiving number": "9055550100"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    voicemail = {"Caller": "9055550101", "Receiving number": "voicemail",
                 "Calling/Receiving": "Calling"}
    store.import_csv(_call_csv(
        root, {**transfer, "Start time": "2026-Dec-21 09:00:20 EST"},
        {**root, "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 10:00:20 EST",
         "End time": "2026-Dec-21 10:01:00 EST", "Call duration": "00:00:00"},
        {**root, "Start time": "2026-Dec-21 23:59:00 EST",
         "End time": "2026-Dec-22 00:02:00 EST"},
        {**transfer, "Start time": "2026-Dec-22 00:00:00 EST",
         "End time": "2026-Dec-22 00:02:00 EST"},
        {**voicemail, "Start time": "2026-Dec-22 00:00:00 EST",
         "End time": "2026-Dec-22 00:02:00 EST"},
        {"Caller": "4165550102", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 11:00:00 EST", "End time": "2026-Dec-21 11:01:00 EST"},
        {**voicemail, "Start time": "2026-Dec-21 11:00:00 EST",
         "End time": "2026-Dec-21 11:01:00 EST"},
        {"Receiving number": "9055550102", "Call duration": "00:00:00",
         "Start time": "2026-Dec-19 09:00:00 EST", "End time": "2026-Dec-19 09:01:00 EST"},
        {**voicemail, "Caller": "9055550102", "Start time": "2026-Dec-19 09:00:00 EST",
         "End time": "2026-Dec-19 09:01:00 EST"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    def outcomes(date):
        page = client.get(f"/insights?from_date={date}&to_date={date}").get_data(as_text=True)
        section = page.split("<h2>Receptionist transfer outcomes</h2>", 1)[1].split("</section>", 1)[0]
        return [
            re.search(rf">{label}</span>\s*<strong>([^<]+)", section).group(1).strip()
            for label in ("Not identified as missed", "Missed", "Reached voicemail")
        ]

    assert outcomes("2026-12-21") == ["1", "2", "1"]
    assert outcomes("2026-12-22") == ["0", "0", "0"]
    assert outcomes("2026-12-19") == ["0", "0", "0"]
    store.save_business_lines({"Fax": "9055550103"})
    assert outcomes("2026-12-21") == ["Not configured"] * 3


def test_missed_calls_follow_receptionist_transfer_not_cdr_flag(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    root = {"Caller": "4165550100", "Receiving number": "9055550100"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    voicemail = {"Caller": "9055550101", "Receiving number": "voicemail",
                 "Calling/Receiving": "Calling"}
    store.import_csv(_call_csv(
        {**voicemail, "Start time": "2026-Dec-21 09:00:20 EST"},
        {**root, "Start time": "2026-Dec-21 09:00:20 EST"},
        {**transfer, "Start time": "2026-Dec-21 09:00:20 EST"},
        root,
        {**transfer, "Start time": "2026-Dec-21 09:00:20 EST"},
        {**root, "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 10:00:20 EST",
         "End time": "2026-Dec-21 10:01:00 EST", "Call duration": "00:00:00"},
        {**root, "Start time": "2026-Dec-21 11:00:00 EST",
         "End time": "2026-Dec-21 11:01:00 EST", "Missed call": "Yes"},
        {**transfer, "Start time": "2026-Dec-21 11:00:20 EST",
         "End time": "2026-Dec-21 11:01:00 EST"},
        {**root, "Start time": "2026-Dec-21 12:00:00 EST",
         "End time": "2026-Dec-21 12:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 12:00:20 EST",
         "End time": "2026-Dec-21 12:01:00 EST", "Call duration": ""},
        {"Caller": "4165550102", "Receiving number": "9055550101", "Missed call": "Yes",
         "Start time": "2026-Dec-21 13:00:00 EST", "End time": "2026-Dec-21 13:01:00 EST"},
        {**voicemail, "Start time": "2026-Dec-21 13:00:00 EST",
         "End time": "2026-Dec-21 13:01:00 EST"},
    ))
    metrics = store.voicemail_route_metrics("2026-12-21", "2026-12-21")
    assert metrics.missed == 2
    assert metrics.receptionist == 2
    assert metrics.missed_to_voicemail == 1


def test_missed_calls_skip_ambiguous_transfers_and_use_each_leg_date(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    root = {"Caller": "4165550100", "Receiving number": "9055550100"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    store.import_csv(_call_csv(
        {**root, "Start time": "2026-Dec-21 23:59:00 EST",
         "End time": "2026-Dec-22 00:02:00 EST"},
        {**transfer, "Start time": "2026-Dec-22 00:00:00 EST",
         "End time": "2026-Dec-22 00:02:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-22 00:00:00 EST", "End time": "2026-Dec-22 00:02:00 EST"},
        {**root, "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {**root, "Caller": "4165550102", "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 10:00:20 EST",
         "End time": "2026-Dec-21 10:01:00 EST", "Call duration": "00:00:00"},
    ))
    first = store.voicemail_route_metrics("2026-12-21", "2026-12-21")
    second = store.voicemail_route_metrics("2026-12-22", "2026-12-22")
    assert (first.missed, first.missed_to_voicemail) == (1, 0)
    assert (second.missed, second.missed_to_voicemail) == (0, 1)
    store.save_business_lines({"Receptionist": "9055550101"})
    unconfigured = store.voicemail_route_metrics("", "")
    assert unconfigured.missed is None
    assert unconfigured.missed_to_voicemail is None
    store.save_business_lines({"Autoattendant": "9055550100"})
    store.import_csv(_call_csv({
        "Caller": "9055550100", "Receiving number": "unknown", "Calling/Receiving": "Calling",
    }))
    assert store.voicemail_route_metrics("", "").unclassified == 1


def test_historical_receptionist_missed_calls_include_zero_duration_and_voicemail(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550100", "activation_date": "2026-04-27"},
    )
    store.import_csv(_call_csv(
        {"Start time": "2026-Apr-26 10:00:00 EDT", "End time": "2026-Apr-26 10:01:00 EDT",
         "Call duration": "00:00:00"},
        {"Start time": "2026-Apr-26 10:00:30 EDT", "End time": "2026-Apr-26 10:01:00 EDT",
         "Call duration": "00:00:00"},
        {"Start time": "2026-Apr-26 11:00:00 EDT", "End time": "2026-Apr-26 11:01:00 EDT"},
        {"Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Apr-26 11:00:00 EDT", "End time": "2026-Apr-26 11:01:00 EDT"},
        {"Start time": "2026-Apr-26 12:00:00 EDT", "End time": "2026-Apr-26 12:01:00 EDT",
         "Missed call": "Yes"},
        {"Start time": "2026-Apr-26 13:00:00 EDT", "End time": "2026-Apr-26 13:01:00 EDT",
         "Call duration": ""},
        {"Start time": "2026-Apr-26 14:00:00 EDT", "End time": "2026-Apr-26 14:01:00 EDT",
         "Call duration": "00:00:00"},
        {"Start time": "2026-Apr-26 14:00:30 EDT", "End time": "2026-Apr-26 14:01:00 EDT"},
        {"Start time": "2026-Apr-26 23:59:00 EDT", "End time": "2026-Apr-27 00:01:00 EDT",
         "Call duration": "00:00:00"},
        {"Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Apr-27 00:00:00 EDT", "End time": "2026-Apr-27 00:01:00 EDT"},
        {"Start time": "2026-Apr-27 10:00:00 EDT", "End time": "2026-Apr-27 10:01:00 EDT",
         "Call duration": "00:00:00"},
        {"Start time": "2026-Apr-27 11:00:00 EDT", "End time": "2026-Apr-27 11:01:00 EDT"},
        {"Caller": "9055550100", "Receiving number": "9055550101", "Calling/Receiving": "Calling",
         "Start time": "2026-Apr-27 11:00:10 EDT", "End time": "2026-Apr-27 11:01:00 EDT",
         "Call duration": "00:00:00"},
    ))
    earlier = store.voicemail_route_metrics("2026-04-26", "2026-04-26")
    later = store.voicemail_route_metrics("2026-04-27", "2026-04-27")
    assert earlier.missed == 3
    assert earlier.missed_to_voicemail == 1
    assert earlier.missed_by_day == {"2026-04-26": 3}
    assert later.missed == 1
    assert later.missed_to_voicemail == 1
    assert later.receptionist == 1
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/insights?from_date=2026-04-26&to_date=2026-04-27").get_data(as_text=True)
    assert re.search(r'Missed calls</span>\s*<span class="legend-value">4<small>50\.0%', page)
    assert re.search(r'Missed calls</span>\s*<strong>4\s*<small>\s*50\.0%'
                     r'\s+of known incoming calls ·\s*100\.0%\s+of receptionist transfers', page)
    assert re.search(r'<tr><th scope="row">2026-04-26</th>\s*'
                     r'<td>6</td>\s*<td>1</td>\s*<td>0</td>\s*<td>3</td>', page)
    assert re.search(r'<tr><th scope="row">2026-04-27</th>\s*'
                     r'<td>2</td>\s*<td>1</td>\s*<td>2</td>\s*<td>1</td>', page)
    store.save_business_lines({"Fax": "9055550103"})
    assert store.voicemail_route_metrics("2026-04-26", "2026-04-26").missed == 3
    historical_only = client.get(
        "/insights?from_date=2026-04-26&to_date=2026-04-26"
    ).get_data(as_text=True)
    assert re.search(r'Missed calls</span>\s*<span class="legend-value">3<small>50\.0%',
                     historical_only)
    assert re.search(r'Missed calls</span>\s*<strong>3\s*<small>\s*50\.0%'
                     r'\s+of known incoming calls ·\s*receptionist transfers not configured',
                     historical_only)
    assert re.search(r'<tr><th scope="row">2026-04-26</th>\s*'
                     r'<td>6</td>\s*<td>1</td>\s*<td>Not configured</td>\s*<td>3</td>',
                     historical_only)


def test_historical_missed_calls_ignore_ambiguous_voicemail_and_self_calls(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Fax": "9055550103"},
        {"number": "9055550100", "activation_date": "2026-04-27"},
    )
    store.import_csv(_call_csv(
        {"Start time": "2026-Apr-26 10:00:00 EDT", "End time": "2026-Apr-26 10:01:00 EDT",
         "Call duration": "00:00:00"},
        {"Caller": "4165550102", "Start time": "2026-Apr-26 10:00:00 EDT",
         "End time": "2026-Apr-26 10:01:00 EDT"},
        {"Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Apr-26 10:00:00 EDT", "End time": "2026-Apr-26 10:01:00 EDT"},
        {"Caller": "9055550100", "Start time": "2026-Apr-26 11:00:00 EDT",
         "End time": "2026-Apr-26 11:01:00 EDT", "Call duration": "00:00:00"},
    ))
    metrics = store.voicemail_route_metrics("2026-04-26", "2026-04-26")
    assert metrics.missed == 1
    assert metrics.missed_to_voicemail == 0
    assert metrics.unclassified == 1
    assert store.historical_incoming_calls("2026-04-26", "2026-04-26") == 2


def test_voicemail_access_self_calls_do_not_distort_insights(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550100", "activation_date": "2026-04-27"},
    )
    store.import_csv(_call_csv(
        {"Start time": "2026-Jan-05 09:52:36 EST", "End time": "2026-Jan-05 09:52:43 EST",
         "Call duration": "00:00:07"},
        {"Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Jan-05 09:52:36 EST", "End time": "2026-Jan-05 09:52:38 EST"},
        {"Caller": "+1 (905) 555-0100", "Receiving number": "9055550100",
         "Calling/Receiving": "Calling", "Start time": "2026-Jan-05 10:00:00 EST",
         "End time": "2026-Jan-05 10:00:08 EST"},
        {"Caller": "9055550100", "Receiving number": "+1 (905) 555-0100",
         "Start time": "2026-Jan-05 10:00:00 EST", "End time": "2026-Jan-05 10:00:08 EST"},
        {"Start time": "2026-Dec-21 09:00:00 EST", "End time": "2026-Dec-21 09:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 09:00:00 EST", "End time": "2026-Dec-21 09:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550100",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:00:00 EST",
         "End time": "2026-Dec-21 09:00:08 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550100",
         "Start time": "2026-Dec-21 09:00:00 EST", "End time": "2026-Dec-21 09:00:08 EST"},
    ))
    assert store.historical_incoming_calls() == 1
    assert store.autoattendant_metrics() == (1, 0)
    assert store.voicemail_call_metrics("2026-04-27") == (2, 1)
    routes = store.voicemail_route_metrics("", "")
    assert (routes.missed, routes.receptionist, routes.autoattendant, routes.unclassified) == (
        1, 1, 1, 0,
    )
    daily = store.daily_call_metrics("2026-01-05", "2026-12-21")
    assert daily.historical == {"2026-01-05": 1}
    assert daily.autoattendant == {"2026-12-21": 1}
    assert daily.voicemail == {"2026-01-05": 1, "2026-12-21": 1}
    assert store.metrics()[0] == 8
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert re.search(r'<tr><th scope="row">2026-12-21</th>\s*'
                     r'<td>1</td>\s*<td>1</td>\s*<td>1</td>\s*<td>0</td>', page)
    assert re.search(r'Autoattendant → voicemail</span>\s*<strong>1\s*</strong>', page)


def test_insights_shows_missed_call_percentages_and_separate_route_slice(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550102", "activation_date": "2026-12-20"},
    )
    root = {"Caller": "4165550100", "Receiving number": "9055550100"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    store.import_csv(_call_csv(
        {"Receiving number": "9055550102", "Start time": "2026-Dec-19 09:00:00 EST",
         "End time": "2026-Dec-19 09:01:00 EST"},
        root,
        {**transfer, "Start time": "2026-Dec-21 09:00:20 EST",
         "Call duration": "00:00:00"},
        {**root, "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 10:00:20 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 10:00:20 EST", "End time": "2026-Dec-21 10:01:00 EST"},
        {**root, "Start time": "2026-Dec-21 11:00:00 EST",
         "End time": "2026-Dec-21 11:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 11:00:20 EST",
         "End time": "2026-Dec-21 11:01:00 EST"},
        {**root, "Start time": "2026-Dec-21 12:00:00 EST",
         "End time": "2026-Dec-21 12:01:00 EST"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/insights?from_date=2026-12-19&to_date=2026-12-21").get_data(as_text=True)
    assert 'aria-label="5 displayed incoming calls in the pie chart"' in page
    assert re.search(r'Missed calls</span>\s*<span class="legend-value">2'
                     r'<small>40\.0%</small>', page)
    assert re.search(r'receptionist \(not identified as missed\)</span>\s*'
                     r'<span class="legend-value">1<small>20\.0%</small>', page)
    assert re.search(r'Missed calls</span>\s*<strong>2\s*<small>\s*40\.0%'
                     r'\s+of known incoming calls ·\s*66\.7%\s+of receptionist transfers', page)
    assert re.search(r'Receptionist Missed Calls -&gt; voicemail</span>\s*'
                     r'<span class="legend-value">1<small>20\.0%</small>', page)
    assert 'background: conic-gradient(' in page
    assert re.search(r'<div class="card-label">To receptionist</div>\s*'
                     r'<span class="card-number">3</span>', page)

    empty = client.get("/insights?from_date=2026-12-22&to_date=2026-12-22").get_data(as_text=True)
    assert re.search(r'Missed calls</span>\s*<strong>0\s*<small>\s*N/A'
                     r'\s+of known incoming calls ·\s*N/A\s+of receptionist transfers', empty)
    no_transfers = client.get(
        "/insights?from_date=2026-12-19&to_date=2026-12-19"
    ).get_data(as_text=True)
    assert re.search(r'Missed calls</span>\s*<strong>0\s*<small>\s*0\.0%'
                     r'\s+of known incoming calls ·\s*N/A\s+of receptionist transfers', no_transfers)
    store.save_business_lines({"Fax": "9055550103"}, {})
    unconfigured = client.get(
        "/insights?from_date=2026-12-19&to_date=2026-12-21"
    ).get_data(as_text=True)
    assert re.search(r'Missed calls</span>\s*<strong>Not configured\s*</strong>', unconfigured)


def test_insights_does_not_create_negative_slice_for_inconsistent_estimates(tmp_path, monkeypatch):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    store.import_csv(_call_csv(
        {},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Call duration": "00:00:00"},
    ))
    monkeypatch.setattr(CallHistory, "autoattendant_metrics", lambda *args: (1, 0))
    page = _logged_in(create_app(str(tmp_path), "admin", "secret")).get(
        "/insights?from_date=2026-12-21&to_date=2026-12-21"
    ).get_data(as_text=True)
    assert "estimates could not be reconciled" in page
    outcomes = page.split("<h2>Receptionist transfer outcomes</h2>", 1)[1].split("</section>", 1)[0]
    assert len(re.findall(r"<strong>\s*Unavailable\s*</strong>", outcomes)) == 3
    assert re.search(r'Autoattendant → receptionist</span>\s*'
                     r'<span class="legend-value">0', page)
    assert "of receptionist transfers" not in page


def test_insights_daily_and_monthly_call_trends_match_existing_counts(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550102", "activation_date": "2026-12-20"},
    )
    root = {"Caller": "4165550100", "Receiving number": "9055550100",
            "Start time": "2026-Dec-21 23:59:00 EST",
            "End time": "2026-Dec-22 00:01:00 EST"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:00 EST",
                "End time": "2026-Dec-22 00:01:00 EST"}
    voicemail = {"Caller": "9055550101", "Receiving number": "voicemail",
                 "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:00 EST",
                 "End time": "2026-Dec-22 00:01:00 EST"}
    store.import_csv(_call_csv(
        voicemail, root, transfer, root, voicemail,
        {"Receiving number": "9055550102", "Start time": "2026-Dec-19 09:00:00 EST",
         "End time": "2026-Dec-19 09:01:00 EST"},
        {"Start time": "2027-Jan-01 09:00:00 EST", "End time": "2027-Jan-01 09:01:00 EST"},
        {"Start time": "2027-Jan-02 09:00:00 EST", "End time": "2027-Jan-02 09:01:00 EST"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    url = "/insights?from_date=2026-12-19&to_date=2027-01-01"

    def rows(page):
        section = page.split("<h2>Incoming call trends</h2>", 1)[1].split("</section>", 1)[0]
        return {
            period: re.findall(r"<td>([^<]+)</td>", columns)
            for period, columns in re.findall(
                r'<tr><th scope="row">([^<]+)</th>(.*?)</tr>', section, re.S
            )
        }

    daily = client.get(url).get_data(as_text=True)
    assert 'value="daily" aria-pressed="true"' in daily
    daily_rows = rows(daily)
    assert len(daily_rows) == 14
    assert daily_rows["2026-12-19"] == ["1", "0", "0", "0"]
    assert daily_rows["2026-12-21"] == ["1", "0", "1", "1"]
    assert daily_rows["2026-12-22"] == ["0", "1", "0", "0"]
    assert daily_rows["2026-12-23"] == ["0", "0", "0", "0"]
    assert daily_rows["2027-01-01"] == ["1", "0", "1", "0"]
    assert "2027-01-02" not in daily_rows
    assert 'aria-label="Daily call trends; exact values are in the table below"' in daily
    monthly = client.get(url + "&group_by=monthly").get_data(as_text=True)
    assert 'value="monthly" aria-pressed="true"' in monthly
    assert rows(monthly) == {
        "2026-12": ["2", "1", "1", "1"],
        "2027-01": ["1", "0", "1", "0"],
    }
    daily_metrics = store.daily_call_metrics("2026-12-19", "2027-01-01")
    assert sum(daily_metrics.autoattendant.values()) == sum(store.autoattendant_metrics(
        "2026-12-19", "2027-01-01"
    ))
    assert sum(daily_metrics.historical.values()) == store.historical_incoming_calls(
        "2026-12-19", "2027-01-01"
    )
    assert sum(daily_metrics.voicemail.values()) == store.voicemail_call_metrics(
        None, "2026-12-19", "2027-01-01"
    )[0]
    assert store.voicemail_route_metrics("2026-12-19", "2027-01-01").missed_by_day == {
        "2026-12-21": 1,
    }

    store.save_business_lines({"Fax": "9055550103"}, {})
    unavailable = rows(client.get(url + "&group_by=monthly").get_data(as_text=True))
    assert unavailable["2026-12"] == ["Not configured", "1", "Not configured", "Not configured"]


def test_insights_trend_limits_and_invalid_grouping(tmp_path):
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    start = datetime.date(2010, 1, 1)
    last_day = start + datetime.timedelta(days=3659)
    daily_limit = client.get(
        f"/insights?from_date={start.isoformat()}&to_date={last_day.isoformat()}"
    ).get_data(as_text=True)
    assert daily_limit.count('<tr><th scope="row">') == 3660
    monthly_limit = client.get(
        "/insights?from_date=1900-01-01&to_date=1999-12-31&group_by=monthly"
    ).get_data(as_text=True)
    assert monthly_limit.count('<tr><th scope="row">') == 1200
    url = "/insights?from_date=1900-01-01&to_date=2026-12-31"
    daily = client.get(url).get_data(as_text=True)
    assert "exceeds 3,660 days" in daily
    assert "select Monthly" in daily
    monthly = client.get(url + "&group_by=monthly").get_data(as_text=True)
    assert "exceeds 1,200 months" in monthly
    assert client.get(url + "&group_by=yearly").status_code == 400


def test_autoattendant_metrics_estimate_transfers_by_end_time(tmp_path):
    store = CallHistory(str(tmp_path))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert store.autoattendant_metrics() is None
    store.save_business_lines({"Autoattendant": "9055550100"})
    assert store.autoattendant_metrics() is None
    assert "Not configured" in client.get("/insights").get_data(as_text=True)

    store.save_business_lines({
        "Autoattendant": "9055550100", "Receptionist": "9055550101",
    })
    assert store.autoattendant_metrics() == (0, 0)
    auto = {"Receiving number": "9055550100"}
    reception = {
        "Caller": "9055550100", "Receiving number": "9055550101",
        "Calling/Receiving": "Calling",
    }
    store.import_csv(_call_csv(
        {**auto, "End time": "2026-Dec-21 09:05:00 EST", "Call transfer": "Used"},
        {**auto, "Start time": "2026-Dec-21 09:02:00 EST",
         "End time": "2026-Dec-21 09:05:00 EST"},
        {**auto, "Caller": "4165550101", "End time": "2026-Dec-21 09:05:00 EST"},
        {**reception, "Start time": "2026-Dec-21 09:02:00 EST",
         "End time": "2026-dec-21 09:05:00 EDT"},
        {**auto, "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:05:00 EST"},
        {**reception, "Caller": "9055550102", "End time": "2026-Dec-21 10:05:00 EST"},
        {**reception, "Calling/Receiving": "Receiving",
         "End time": "2026-Dec-21 10:05:00 EST"},
        {**auto, "Start time": "2026-Dec-21 11:00:00 EST",
         "End time": "2026-Dec-21 11:05:00 EST"},
        {**reception, "Start time": "2026-Dec-21 11:00:00 EST",
         "End time": "2026-Dec-21 11:06:00 EST"},
    ))
    assert store.autoattendant_metrics() == (3, 1)
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert re.search(r'Autoattendant only</span>\s*<span class="legend-value">3', page)
    assert re.search(r'Autoattendant → receptionist \(not identified as missed\)</span>\s*'
                     r'<span class="legend-value">1', page)
    assert "None of these matches proves a call route" in " ".join(page.split())


def test_historical_receptionist_metrics_use_activation_date(tmp_path):
    store = CallHistory(str(tmp_path))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    auto = {"Receiving number": "9055550100"}
    reception = {
        "Caller": "9055550100", "Receiving number": "9055550101",
        "Calling/Receiving": "Calling",
    }
    store.import_csv(_call_csv(
        {**auto, "Start time": "2026-Apr-26 23:59:00 EDT",
         "End time": "2026-Apr-26 23:59:50 EDT"},
        {**auto, "Start time": "2026-Apr-26 23:59:30 EDT",
         "End time": "2026-Apr-26 23:59:50 EDT"},
        {**auto, "Caller": "4165550101", "Start time": "2026-Apr-26 23:58:00 EDT",
         "End time": "2026-Apr-26 23:58:10 EDT"},
        {**reception, "Start time": "2026-Apr-26 23:58:00 EDT",
         "End time": "2026-Apr-26 23:58:10 EDT"},
        {**auto, "Caller": "9055550100", "Start time": "2026-Apr-26 23:57:00 EDT",
         "End time": "2026-Apr-26 23:57:10 EDT"},
        {**auto, "Start time": "2026-Apr-27 00:00:00 EDT",
         "End time": "2026-Apr-27 00:01:00 EDT"},
        {**reception, "Start time": "2026-Apr-27 00:00:10 EDT",
         "End time": "2026-Apr-27 00:01:00 EDT"},
        {**auto, "Start time": "2026-Apr-27 00:02:00 EDT",
         "End time": "2026-Apr-27 00:03:00 EDT"},
        {**auto, "Caller": "9055550100", "Start time": "2026-Apr-27 00:04:00 EDT",
         "End time": "2026-Apr-27 00:04:10 EDT"},
    ))
    data = {
        "csrf_token": webapp._action_token(app, "global", "business-lines"),
        "Autoattendant": "9055550100", "Receptionist": "9055550101",
        "historical_number": "+1 (905) 555-0100", "activation_date": "2026-04-27",
    }
    assert client.post("/calls/business-lines", data=data).status_code == 302
    assert store.historical_business_line() == {
        "number": "9055550100", "activation_date": "2026-04-27",
    }
    assert store.historical_incoming_calls() == 2
    assert store.autoattendant_metrics() == (1, 1)
    page = client.get("/insights?from_date=2026-04-26&to_date=2026-04-27").get_data(as_text=True)
    assert re.search(r'Previous receptionist line \(not identified as missed\)</span>\s*'
                     r'<span class="legend-value">2', page)
    assert re.search(r'Autoattendant only</span>\s*<span class="legend-value">1', page)
    assert re.search(r'Autoattendant → receptionist \(not identified as missed\)</span>\s*'
                     r'<span class="legend-value">1', page)
    assert re.search(r'<div class="card-label">Incoming main line</div>\s*'
                     r'<span class="card-number">4</span>', page)
    settings = client.get("/calls").get_data(as_text=True)
    assert 'name="historical_number" value="9055550100"' in settings
    assert 'name="activation_date" value="2026-04-27"' in settings

    assert client.post("/calls/business-lines", data={
        "csrf_token": data["csrf_token"], "Autoattendant": data["Autoattendant"],
        "Receptionist": data["Receptionist"],
    }).status_code == 302
    assert store.historical_incoming_calls() == 2
    for invalid in (
        {**data, "activation_date": ""},
        {**data, "activation_date": "2026-02-30"},
        {**data, "historical_number": "invalid"},
    ):
        assert client.post("/calls/business-lines", data=invalid).status_code == 400
    assert store.historical_incoming_calls() == 2
    assert store.autoattendant_metrics() == (1, 1)
    assert client.post("/calls/business-lines", data={
        **data, "historical_number": "", "activation_date": "",
    }).status_code == 302
    assert store.historical_incoming_calls() is None
    assert store.autoattendant_metrics() == (2, 2)


def test_fax_metrics_count_incoming_and_outgoing_calls(tmp_path):
    store = CallHistory(str(tmp_path))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert store.fax_metrics() is None
    assert "Not configured" in client.get("/insights").get_data(as_text=True)
    store.save_business_lines({"Fax": "+1 (905) 555-0102"})
    assert store.fax_metrics() == (0, 0)

    incoming = {"Receiving number": "9055550102"}
    outgoing = {
        "Caller": "9055550102", "Receiving number": "4165550103",
        "Calling/Receiving": "Calling",
    }
    store.import_csv(_call_csv(
        incoming,
        {**incoming, "Caller": "+1 (416) 555-0100",
         "Start time": "2026-Dec-21 09:00:30 EST"},
        {**incoming, "Caller": "4165550101"},
        {**incoming, "Caller": "Private"},
        outgoing,
        {**outgoing, "Receiving number": "+1 (416) 555-0103",
         "Start time": "2026-Dec-21 09:00:30 EST"},
        {**outgoing, "End time": "2026-Dec-21 09:02:00 EST"},
        {**incoming, "Calling/Receiving": "Calling"},
        {**outgoing, "Calling/Receiving": "Receiving"},
        {**incoming, "Caller": "9055550102"},
    ))
    assert store.fax_metrics() == (3, 2)
    page = client.get("/insights?from_date=2026-12-21&to_date=2026-12-21").get_data(as_text=True)
    assert "3 incoming · 2 outgoing" in page
    assert "a fax was delivered" in page

    store.save_business_lines({"Fax": "9055550199"})
    assert store.fax_metrics() == (0, 0)


def test_period_metrics_and_timelines_use_earliest_call_start(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({
        "Autoattendant": "9055550100", "Receptionist": "9055550101", "Fax": "9055550102",
    })
    auto = {"Receiving number": "9055550100"}
    transfer = {
        "Caller": "9055550100", "Receiving number": "9055550101",
        "Calling/Receiving": "Calling",
    }
    store.import_csv(_call_csv(
        {**auto, "Start time": "2026-Dec-21 23:59:30 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {**auto, "Start time": "2026-Dec-22 00:00:00 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-22 00:00:10 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:30 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {**auto, "Caller": "4165550101", "Start time": "2026-Dec-22 09:00:00 EST",
         "End time": "2026-Dec-22 09:01:00 EST"},
        {**auto, "Caller": "4165550102", "Start time": "2026-Dec-22 09:00:00 EST",
         "End time": "2026-Dec-22 09:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-22 09:00:10 EST",
         "End time": "2026-Dec-22 09:01:00 EST"},
        {"Receiving number": "9055550102", "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "9055550102", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 10:00:00 EST",
         "End time": "2026-Dec-22 10:01:00 EST"},
    ))
    assert store.autoattendant_metrics("2026-12-21", "2026-12-21") == (0, 1)
    assert store.autoattendant_metrics("2026-12-22", "2026-12-22") == (1, 1)
    assert store.fax_metrics("2026-12-21", "2026-12-21") == (1, 0)
    assert store.fax_metrics("2026-12-22", "2026-12-22") == (0, 1)
    assert store.voicemail_call_metrics(None, "2026-12-21", "2026-12-21") == (0, None)
    assert store.voicemail_call_metrics(None, "2026-12-22", "2026-12-22") == (1, None)
    previous_day = store.recent_autoattendant_calls("2026-12-21", "2026-12-21")
    assert previous_day is not None and len(previous_day) == 1
    assert not previous_day[0].ambiguous
    assert [leg["Receiving number"] for leg in previous_day[0].legs] == [
        "9055550100", "9055550101", "voicemail",
    ]
    next_day = store.recent_autoattendant_calls("2026-12-22", "2026-12-22")
    assert next_day is not None and len(next_day) == 2
    assert all(call.ambiguous and len(call.legs) == 1 for call in next_day)


def test_historical_call_spanning_activation_is_counted_once(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550100", "activation_date": "2026-04-27"},
    )
    store.import_csv(_call_csv(
        {"Start time": "2026-Apr-26 23:59:00 EDT", "End time": "2026-Apr-27 00:01:00 EDT"},
        {"Start time": "2026-Apr-27 00:00:00 EDT", "End time": "2026-Apr-27 00:01:00 EDT"},
    ))
    assert store.historical_incoming_calls("2026-04-26", "2026-04-26") == 1
    assert store.historical_incoming_calls("2026-04-27", "2026-04-27") == 0
    assert store.autoattendant_metrics("2026-04-27", "2026-04-27") == (0, 0)


def test_action_reports_and_technician_followup(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    assert app.test_client().get("/reports").status_code == 302
    client = _logged_in(app)
    messages = {
        "rx": ("Voicemail date: November 05, 2026\n", "Please refill my rX."),
        "prescription": ("", "A PRESCRIPTION is needed."),
        "completed": ("", "Rx completed."),
        "tech": ("", "Technician needed for prescription."),
        "plain": ("", "Please call me."),
        "plural": ("", "We cannot find our latest prescriptions."),
        "embedded_rx": ("", "Please check the foRX information."),
        "metadata": ("Caller ID: Rx\n", "No matching words."),
    }
    ids = {}
    for name, (metadata, text) in messages.items():
        path = tmp_path / f"{name}.txt"
        path.write_text(f"{metadata}\nTranscript:\n{text}", encoding="utf-8")
        ids[name] = parse_transcript(path).record_id
    for name, status in (("completed", "completed"), ("tech", "technician_required"),
                         ("prescription", "in_progress")):
        response = client.post(f"/transcript/{ids[name]}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, ids[name], "followup"),
        })
        assert response.status_code == 302

    index = client.get("/?date=2026-11-05&sort=oldest").get_data(as_text=True)
    assert index.index(">Insights</a>") < index.index(">Reports</a>") < index.index(">Settings</a>")
    url = html.unescape(re.search(r'href="([^"]+)">Reports</a>', index).group(1))
    page = client.get(url + "&report_followup=").get_data(as_text=True)
    assert "date=2026-11-05" in html.unescape(page.split("← Back to messages")[0])
    tabs = {}
    for name in ("Doctor Actions", "Front Desk Actions", "Technician Actions"):
        match = re.search(rf'<a href="([^"]+)"[^>]*>{name} \(\d+\)</a>', page)
        assert match is not None
        tabs[name] = html.unescape(match.group(1))
    assert 'aria-current="page">Doctor Actions (6)</a>' in page
    groups = {}
    for name, tab_url in tabs.items():
        tab_page = client.get(tab_url).get_data(as_text=True)
        assert f'aria-current="page">{name} (' in tab_page
        assert "date=2026-11-05" in html.unescape(tab_page.split("← Back to messages")[0])
        assert len(re.findall(r'<section class="report">', tab_page)) == 1
        groups[name] = tab_page.split(f"<h2>{name} (", 1)[1].split("</section>", 1)[0]
    assert client.get("/reports?report=invalid").status_code == 400
    assert {name for name in messages if f">{name}.txt</a>" in groups["Doctor Actions"]} == {
        "rx", "prescription", "completed", "tech", "plural", "embedded_rx"
    }
    assert {name for name in messages if f">{name}.txt</a>" in groups["Front Desk Actions"]} == set(messages)
    assert {name for name in messages if f">{name}.txt</a>" in groups["Technician Actions"]} == {"tech"}
    default_doctor = client.get("/reports").get_data(as_text=True)
    assert ">plural.txt</a>" in default_doctor
    assert ">embedded_rx.txt</a>" in default_doctor
    assert ">metadata.txt</a>" not in default_doctor
    filtered_doctor = client.get(
        "/reports?report_followup=new&report_text=prescription"
    ).get_data(as_text=True)
    assert ">plural.txt</a>" in filtered_doctor
    assert ">embedded_rx.txt</a>" not in filtered_doctor
    assert f'#message-{ids["rx"]}"' in page
    assert f'#message-{ids["tech"]}"' in groups["Technician Actions"]
    assert f'id="message-{ids["tech"]}"' in client.get("/?date=undated").get_data(as_text=True)
    assert "Technician Required" in client.get(f"/transcript/{ids['tech']}").get_data(as_text=True)
    filtered = client.get("/api/transcripts?followup=technician_required").get_json()
    assert [record["filename"] for record in filtered] == ["tech.txt"]
    assert 'name="followup" value="technician_required" checked' in client.get(
        "/?date=undated&followup=technician_required"
    ).get_data(as_text=True)
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert restarted.get("/api/transcripts?followup=technician_required").get_json()[0][
        "filename"
    ] == "tech.txt"

    assert client.post(f"/transcript/{ids['tech']}/followup", data={
        "status": "completed", "followup_token": webapp._action_token(app, ids["tech"], "followup"),
    }).status_code == 302
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = restarted.get(
        "/reports?report=technician&report_followup=technician_required"
    ).get_data(as_text=True)
    assert "Technician Actions (0)" in page
    assert ">tech.txt</a>" not in page


@pytest.mark.parametrize("entry", ["detail", "manage"])
def test_report_message_returns_to_selected_report(tmp_path, entry):
    path = tmp_path / "message.txt"
    path.write_text(
        "Voicemail date: November 05, 2026\nCaller ID: 4165550101\n\n"
        "Transcript:\nMessage.", encoding="utf-8"
    )
    record = parse_transcript(path)
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100"})
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    client.post(f"/transcript/{record.record_id}/followup", data={
        "status": "new",
        "followup_token": webapp._action_token(app, record.record_id, "followup"),
    })
    report = client.get(
        "/reports?report=front_desk&date=2026-10-01&sort=oldest"
        "&report_priority=value:normal&report_followup=new&report_contacts=include"
        "&report_date_from=2026-11-01&report_date_to=2026-11-30"
    ).get_data(as_text=True)
    label = "message.txt" if entry == "detail" else "Manage follow-up"
    match = re.search(rf'href="([^"]+)"[^>]*>{label}</a>', report)
    assert match is not None
    page = client.get(html.unescape(match.group(1))).get_data(as_text=True)

    if entry == "manage":
        detail_link = re.search(
            r'href="([^"]+)"[^>]*\s+aria-label="View transcript details"', page
        )
        assert detail_link is not None
        detail = client.get(html.unescape(detail_link.group(1))).get_data(as_text=True)
        back_to_messages = re.search(r'href="([^"]+)">← Back to transcripts</a>', detail)
        assert back_to_messages is not None
        messages_url = html.unescape(back_to_messages.group(1))
        assert urlsplit(messages_url).fragment == f"message-{record.record_id}"
        page = client.get(messages_url).get_data(as_text=True)
        action = re.search(r'<form method="post" action="([^"]+/followup[^"]*)">', page)
        assert action is not None
        response = client.post(html.unescape(action.group(1)), data={
            "status": "in_progress",
            "followup_token": webapp._action_token(app, record.record_id, "followup"),
        })
        page = client.get(response.location).get_data(as_text=True)

    back = re.search(r'href="([^"]+)">← Back to reports</a>', page)
    assert back is not None
    url = urlsplit(html.unescape(back.group(1)))
    assert url.path == "/reports"
    assert parse_qs(url.query, keep_blank_values=True) == {
        "report": ["front_desk"], "date": ["2026-10-01"], "sort": ["oldest"],
        "report_priority": ["value:normal"], "report_date_from": ["2026-11-01"],
        "report_date_to": ["2026-11-30"],
        "report_followup": ["new"], "report_contacts": ["include"],
    }
    assert url.fragment == f"message-{record.record_id}"


def test_report_header_link_preserves_context_after_transcript_detail(tmp_path):
    path = tmp_path / "message.txt"
    path.write_text(
        "Voicemail date: November 05, 2026\n\nTranscript:\nPrescription refill.",
        encoding="utf-8",
    )
    record = parse_transcript(path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    token = webapp._action_token(app, record.record_id, "followup")
    client.post(f"/transcript/{record.record_id}/followup", data={
        "status": "called_patient", "followup_token": token,
    })
    filters = {
        "report": "doctor", "date": "2026-10-01", "sort": "oldest",
        "report_followup": ["called_patient", "in_progress"],
        "report_text": "prescription", "report_date_from": "2026-11-01",
        "report_date_to": "2026-11-30",
    }
    report = client.get("/reports", query_string=filters).get_data(as_text=True)
    manage = re.search(r'href="([^"]+)"[^>]*>Manage follow-up</a>', report)
    assert manage is not None
    messages = client.get(html.unescape(manage.group(1))).get_data(as_text=True)
    detail_link = re.search(
        r'href="([^"]+)"[^>]*\s+aria-label="View transcript details"', messages
    )
    assert detail_link is not None
    detail = client.get(html.unescape(detail_link.group(1))).get_data(as_text=True)
    back = re.search(r'href="([^"]+)">← Back to transcripts</a>', detail)
    assert back is not None
    messages = client.get(html.unescape(back.group(1))).get_data(as_text=True)
    header = re.search(r'href="([^"]+)">Reports</a>', messages)
    assert header is not None
    url = urlsplit(html.unescape(header.group(1)))
    assert url.path == "/reports"
    assert parse_qs(url.query, keep_blank_values=True) == {
        key: value if isinstance(value, list) else [value]
        for key, value in filters.items()
    }
    assert url.fragment == f"message-{record.record_id}"
    returned = client.get(url.geturl()).get_data(as_text=True)
    assert 'aria-current="page">Doctor Actions (1)</a>' in returned
    assert f'id="message-{record.record_id}"' in returned


@pytest.mark.parametrize("entry", ["header", "message"])
def test_report_context_survives_call_history(tmp_path, entry):
    path = tmp_path / "message.txt"
    path.write_text(
        "Voicemail date: November 05, 2026\nCaller ID: 4165550101\n\n"
        "Transcript:\nPrescription refill.", encoding="utf-8",
    )
    record = parse_transcript(path)
    CallHistory(str(tmp_path)).save_business_lines({"Autoattendant": "9055550100"})
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    client.post(f"/transcript/{record.record_id}/followup", data={
        "status": "called_patient",
        "followup_token": webapp._action_token(app, record.record_id, "followup"),
    })
    filters = {
        "report": "doctor", "date": "2026-10-01", "sort": "oldest",
        "report_followup": ["called_patient", "in_progress"],
        "report_text": "prescription", "report_date_from": "2026-11-01",
        "report_date_to": "2026-11-30",
    }

    def link(page, pattern):
        match = re.search(pattern, page)
        assert match is not None
        return html.unescape(match.group(1))

    report = client.get("/reports", query_string=filters).get_data(as_text=True)
    messages = client.get(link(
        report, r'href="([^"]+)"[^>]*>Manage follow-up</a>'
    )).get_data(as_text=True)
    history_pattern = (
        r'href="([^"]+)">Call history</a>' if entry == "header" else
        r'href="([^"]+)"\s+aria-label="View call history for Caller ID"'
    )
    history = client.get(link(messages, history_pattern)).get_data(as_text=True)
    search_form = re.search(r'<form method="get" action="([^"]+)">(.*?)</form>', history, re.S)
    assert search_form is not None
    fields = [
        (key, html.unescape(value)) for key, value in re.findall(
            r'<input type="hidden" name="([^"]+)" value="([^"]*)">', search_form.group(2)
        ) if key != "call_sort"
    ]
    history = client.get(
        html.unescape(search_form.group(1)),
        query_string=[*fields, ("phone", "4165550101"), ("call_sort", "oldest")],
    ).get_data(as_text=True)
    detail = client.get(link(history, r'href="([^"]+)">View transcript</a>')).get_data(as_text=True)
    history = client.get(link(
        detail, r'href="([^"]+)">← Back to call history</a>'
    )).get_data(as_text=True)
    business_url = link(history, r'<form method="post" action="([^"]+/business-lines[^"]*)">')
    updated = client.post(business_url, data={
        "csrf_token": webapp._action_token(app, "global", "business-lines"),
        "Autoattendant": "9055550100",
    })
    assert updated.status_code == 302
    history = client.get(updated.location).get_data(as_text=True)
    messages = client.get(link(
        history, r'href="([^"]+)">← Back to transcripts</a>'
    )).get_data(as_text=True)
    report_url = urlsplit(link(messages, r'href="([^"]+)">← Back to reports</a>'))
    assert report_url.path == "/reports"
    assert parse_qs(report_url.query, keep_blank_values=True) == {
        key: value if isinstance(value, list) else [value]
        for key, value in filters.items()
    }
    assert report_url.fragment == f"message-{record.record_id}"
    returned = client.get(report_url.geturl()).get_data(as_text=True)
    assert 'aria-current="page">Doctor Actions (1)</a>' in returned
    assert f'id="message-{record.record_id}"' in returned


@pytest.mark.parametrize("via_calendar", [False, True])
def test_report_context_survives_view_callers_messages(tmp_path, via_calendar):
    path = tmp_path / "message.txt"
    path.write_text(
        "Voicemail date: November 05, 2026\nCaller ID: 4165550101\n\n"
        "Transcript:\nPrescription refill.", encoding="utf-8",
    )
    (tmp_path / "earlier.txt").write_text(
        "Voicemail date: October 05, 2026\nCaller ID: 4165550101\n\n"
        "Transcript:\nEarlier message.", encoding="utf-8",
    )
    record = parse_transcript(path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    client.post(f"/transcript/{record.record_id}/followup", data={
        "status": "called_patient",
        "followup_token": webapp._action_token(app, record.record_id, "followup"),
    })
    filters = {
        "report": "doctor", "date": "2026-10-01", "sort": "oldest",
        "report_followup": ["called_patient", "in_progress"],
        "report_text": "prescription", "report_date_from": "2026-11-01",
        "report_date_to": "2026-11-30",
    }

    def link(page, label):
        match = re.search(rf'href="([^"]+)"[^>]*>{re.escape(label)}</a>', page)
        assert match is not None
        return html.unescape(match.group(1))

    report = client.get("/reports", query_string=filters).get_data(as_text=True)
    messages = client.get(link(report, "Manage follow-up")).get_data(as_text=True)
    caller_messages = client.get(link(messages, "View caller's messages")).get_data(as_text=True)
    assert "Messages linked to 4165550101" in caller_messages
    assert "Earlier message." in caller_messages
    if via_calendar:
        caller_messages = client.get(link(caller_messages, "Back to calendar")).get_data(as_text=True)
        assert "Messages for 2026-11-05" in caller_messages
    report_url = urlsplit(link(caller_messages, "← Back to reports"))
    assert report_url.path == "/reports"
    assert parse_qs(report_url.query, keep_blank_values=True) == {
        key: value if isinstance(value, list) else [value]
        for key, value in filters.items()
    }
    assert report_url.fragment == f"message-{record.record_id}"
    returned = client.get(report_url.geturl()).get_data(as_text=True)
    assert 'aria-current="page">Doctor Actions (1)</a>' in returned
    assert f'id="message-{record.record_id}"' in returned


def test_report_phone_filter_and_saved_preset(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    for name, metadata in (
        ("caller", "Caller ID: +1 (416) 555-0101"),
        ("extracted", "Extracted phone: 4165550101"),
        ("other", "Caller ID: 4165550199"),
        ("technician", "Caller ID: 4165550101"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"{metadata}\n\nTranscript:\nRx renewal.", encoding="utf-8",
        )
    record_id = parse_transcript(tmp_path / "technician.txt").record_id
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "technician_required",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    filters = {
        "report": "doctor", "report_phone": "(416) 555-0101",
        "report_text": "renewal", "report_contacts": "include",
    }
    page = client.get("/reports", query_string=filters).get_data(as_text=True)
    assert {name for name in ("caller", "extracted") if f">{name}.txt</a>" in page} == {
        "caller", "extracted",
    }
    assert ">other.txt</a>" not in page and ">technician.txt</a>" not in page
    assert 'name="report_phone" maxlength="1000" value="(416) 555-0101"' in page
    assert '<select name="report_contacts" onchange="this.form.requestSubmit()">' in page
    tab = html.unescape(re.search(r'href="([^"]+)"[^>]*>Technician Actions', page).group(1))
    technician = client.get(tab).get_data(as_text=True)
    assert ">technician.txt</a>" in technician and ">other.txt</a>" not in technician
    assert parse_qs(urlsplit(tab).query)["report_phone"] == [filters["report_phone"]]
    detail = html.unescape(re.search(r'href="([^"]+)"[^>]*>caller.txt</a>', page).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert parse_qs(urlsplit(back).query)["report_phone"] == [filters["report_phone"]]
    assert client.post("/reports/save", data={
        **filters, "saved_report_name": "Phone",
        "csrf_token": webapp._action_token(app, "global", "save-report"),
    }).status_code == 302
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = restarted.get("/reports").get_data(as_text=True)
    saved_url = html.unescape(re.search(r'href="([^"]+)">Phone</a>', page).group(1))
    saved = restarted.get(saved_url, follow_redirects=True)
    assert parse_qs(urlsplit(saved.request.url).query)["report_phone"] == [filters["report_phone"]]
    assert b">caller.txt</a>" in saved.data and b">other.txt</a>" not in saved.data
    assert b"No messages match this report." in client.get(
        "/reports", query_string={"report_phone": "no digits"}
    ).data
    assert client.get("/reports", query_string={"report_phone": "1" * 1001}).status_code == 400
    assert client.post("/reports/save", data={
        **filters, "report_phone": "1" * 1001, "saved_report_name": "Phone",
        "csrf_token": webapp._action_token(app, "global", "save-report"),
    }).status_code == 400


def test_report_filters_compose_and_preserve_context(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    messages = {
        "start": ("Voicemail date: November 05, 2026", "High", "new"),
        "end": ("Email date: 2026-11-07 12:00:00", "High", "new"),
        "outside": ("Voicemail date: November 08, 2026", "High", "new"),
        "undated": ("", "High", "new"),
        "normal": ("Voicemail date: November 06, 2026", "Normal", "new"),
        "progress": ("Voicemail date: November 06, 2026", "High", "in_progress"),
        "tech": ("Voicemail date: November 06, 2026", "High", "technician_required"),
    }
    ids = {}
    for name, (date, priority, status) in messages.items():
        path = tmp_path / f"{name}.txt"
        path.write_text(
            f"{date}\nPriority: {priority}\n\nTranscript:\n{name} Rx.",
            encoding="utf-8",
        )
        ids[name] = parse_transcript(path).record_id
        assert client.post(f"/transcript/{ids[name]}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, ids[name], "followup"),
        }).status_code == 302

    default = client.get("/reports?report=technician").get_data(as_text=True)
    assert 'name="report_followup" value="technician_required" checked' in default
    assert 'aria-current="page">Technician Actions (1)</a>' in default
    assert ">tech.txt</a>" in default and ">start.txt</a>" not in default
    doctor = client.get("/reports").get_data(as_text=True)
    tab = html.unescape(re.search(r'href="([^"]+)"[^>]*>Technician Actions \(1\)', doctor).group(1))
    assert "report_followup" not in parse_qs(urlsplit(tab).query, keep_blank_values=True)
    tab_page = client.get(tab).get_data(as_text=True)
    assert ">tech.txt</a>" in tab_page
    detail = html.unescape(re.search(r'href="([^"]+)"[^>]*>tech.txt</a>', tab_page).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert "report_followup" not in parse_qs(urlsplit(back).query, keep_blank_values=True)
    assert ">tech.txt</a>" in client.get(back).get_data(as_text=True)
    outside_range = client.get(
        "/reports?report=technician&report_date_from=2026-11-07"
    ).get_data(as_text=True)
    assert "Technician Actions (0)" in outside_range and ">tech.txt</a>" not in outside_range
    filters = {
        "report": "doctor", "date": "2026-10-01", "priority": "missing",
        "report_priority": "value:high", "report_followup": "new",
        "report_date_from": "2026-11-05", "report_date_to": "2026-11-07",
    }
    page = client.get("/reports", query_string=filters).get_data(as_text=True)
    assert {name for name in messages if f">{name}.txt</a>" in page} == {"start", "end"}
    assert "Priority: High" in page and "Print report" in page and "@media print" in page
    assert "2026-11-05 to 2026-11-07" in page
    tab = html.unescape(re.search(r'href="([^"]+)"[^>]*>Front Desk Actions', page).group(1))
    assert {name for name in messages if f">{name}.txt</a>" in client.get(
        tab
    ).get_data(as_text=True)} == {"start", "end"}
    detail = html.unescape(re.search(r'href="([^"]+)"[^>]*>start.txt</a>', page).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert parse_qs(urlsplit(back).query, keep_blank_values=True) == {
        key: [value] for key, value in filters.items()
    }
    tech = client.get("/reports", query_string={
        **filters, "report": "technician", "report_followup": "technician_required",
    }).get_data(as_text=True)
    assert ">tech.txt</a>" in tech and "Technician Actions (1)" in tech
    overridden_status = client.get("/reports", query_string={
        **filters, "report": "technician", "report_followup": "in_progress",
    }).get_data(as_text=True)
    assert ">progress.txt</a>" not in overridden_status and ">tech.txt</a>" in overridden_status
    all_statuses = client.get("/reports", query_string={
        **filters, "report_followup": "",
    }).get_data(as_text=True)
    assert {name for name in messages if f">{name}.txt</a>" in all_statuses} == {
        "start", "end", "progress", "tech",
    }
    no_dates = client.get("/reports", query_string={
        **filters, "report_date_from": "", "report_date_to": "",
    }).get_data(as_text=True)
    assert ">undated.txt</a>" in no_dates
    assert client.post(f"/transcript/{ids['start']}/priority", data={
        "action": "save", "priority": "Urgent",
        "priority_token": webapp._action_token(app, ids["start"], "priority"),
    }).status_code == 302
    overridden = client.get("/reports", query_string=filters).get_data(as_text=True)
    assert ">start.txt</a>" not in overridden and ">end.txt</a>" in overridden
    urgent = client.get("/reports", query_string={
        **filters, "report_priority": "value:urgent",
    }).get_data(as_text=True)
    assert ">start.txt</a>" in urgent and "Priority: Urgent" in urgent
    for invalid in (
        {"report_priority": "invalid"}, {"report_followup": "invalid"},
        {"report_date_from": "2026-02-30"},
        {"report_date_from": "2026-11-08", "report_date_to": "2026-11-07"},
    ):
        assert client.get("/reports", query_string=invalid).status_code == 400


def test_multiple_filter_values_and_navigation(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100"})
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    messages = (
        ("high", "High", "new", "November 05, 2026"),
        ("blank", "", "in_progress", "November 05, 2026"),
        ("normal", "Normal", "completed", "November 05, 2026"),
        ("completed", "High", "completed", "November 05, 2026"),
        ("outside", "High", "new", "November 06, 2026"),
    )
    for name, priority, status, date in messages:
        path = tmp_path / f"{name}.txt"
        path.write_text(
            f"Voicemail date: {date}\nPriority: {priority}\nCaller ID: 4165550101\n\n"
            f"Transcript:\n{name} Rx.",
            encoding="utf-8",
        )
        record_id = parse_transcript(path).record_id
        assert client.post(f"/transcript/{record_id}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, record_id, "followup"),
        }).status_code == 302

    filters = {
        "priority": ["value:high", "value:normal"], "followup": ["new", "in_progress"],
        "date_from": "2026-11-05", "date_to": "2026-11-05",
    }
    api = client.get("/api/transcripts", query_string=filters)
    assert {row["filename"] for row in api.json} == {"high.txt", "blank.txt"}
    exact = client.get("/api/transcripts", query_string={
        **filters, "priority": ["value:Normal", "missing"],
    })
    assert {row["filename"] for row in exact.json} == {"blank.txt"}
    unfiltered = client.get("/api/transcripts", query_string={
        "priority": "", "followup": "", "date_from": "2026-11-05", "date_to": "2026-11-05",
    })
    assert {row["filename"] for row in unfiltered.json} == {
        "high.txt", "blank.txt", "normal.txt", "completed.txt",
    }
    for key in ("priority", "followup"):
        assert client.get("/api/transcripts", query_string={
            **filters, key: [filters[key][0], "invalid"],
        }).status_code == 400
    page = client.get("/", query_string={
        **filters, "date": "2026-11-05", "month": "2026-11",
    }).get_data(as_text=True)
    assert "high Rx." in page and "blank Rx." in page
    assert "normal Rx." not in page and "completed Rx." not in page
    for key, values in (("priority", filters["priority"]), ("followup", filters["followup"])):
        for value in values:
            assert f'name="{key}" value="{value}" checked' in page
            assert f'type="hidden" name="{key}" value="{value}"' in page
    day = html.unescape(re.search(
        r'href="([^"]+)"\s+aria-label="2026-11-05, 2 transcripts"', page
    ).group(1))
    assert parse_qs(urlsplit(day).query)["priority"] == filters["priority"]
    assert parse_qs(urlsplit(day).query)["followup"] == filters["followup"]
    action = html.unescape(re.search(
        r'<form method="post" action="([^"]+/followup[^"]*)">', page
    ).group(1))
    action_id = action.split("/transcript/", 1)[1].split("/", 1)[0]
    response = client.post(action, data={
        "status": "in_progress", "followup_token": webapp._action_token(app, action_id, "followup"),
    })
    assert parse_qs(urlsplit(response.location).query)["priority"] == filters["priority"]
    assert parse_qs(urlsplit(response.location).query)["followup"] == filters["followup"]

    history_url = html.unescape(re.search(r'href="([^"]+)">Call history</a>', page).group(1))
    history = client.get(history_url).get_data(as_text=True)
    for key, values in (("priority", filters["priority"]), ("followup", filters["followup"])):
        for value in values:
            assert f'name="return_{key}" value="{value}"' in history
    back = html.unescape(re.search(r'href="([^"]+)">← Back to transcripts</a>', history).group(1))
    assert parse_qs(urlsplit(back).query)["priority"] == filters["priority"]
    assert parse_qs(urlsplit(back).query)["followup"] == filters["followup"]

    report_filters = {
        "report": "doctor", "report_priority": ["value:high", "value:normal"],
        "report_followup": ["", "new", "in_progress"],
        "report_date_from": "2026-11-05", "report_date_to": "2026-11-05",
        "priority": ["value:high", "value:normal"], "followup": ["new", "completed"],
    }
    report = client.get("/reports", query_string=report_filters).get_data(as_text=True)
    assert ">high.txt</a>" in report and ">blank.txt</a>" in report
    assert ">normal.txt</a>" not in report and ">completed.txt</a>" not in report
    assert "Priority: High, Normal · Follow-up: New, In progress" in report
    tab = html.unescape(re.search(r'href="([^"]+)"[^>]*>Front Desk Actions', report).group(1))
    tab_args = parse_qs(urlsplit(tab).query, keep_blank_values=True)
    assert tab_args["report_priority"] == ["value:high", "value:normal"]
    assert tab_args["report_followup"] == ["new", "in_progress"]
    assert tab_args["priority"] == ["value:high", "value:normal"]
    detail_url = html.unescape(re.search(r'href="([^"]+)"[^>]*>high.txt</a>', report).group(1))
    detail = client.get(detail_url).get_data(as_text=True)
    for key, values in (("report_priority", ["value:high", "value:normal"]),
                        ("report_followup", ["new", "in_progress"])):
        for value in values:
            assert f'name="return_{key}" value="{value}"' in detail
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail).group(1))
    back_args = parse_qs(urlsplit(back).query, keep_blank_values=True)
    assert back_args["report_priority"] == ["value:high", "value:normal"]
    assert back_args["report_followup"] == ["new", "in_progress"]

    all_statuses = client.get("/reports?report=doctor&report_followup=").get_data(as_text=True)
    assert ">completed.txt</a>" in all_statuses
    tab = html.unescape(re.search(r'href="([^"]+)"[^>]*>Front Desk Actions', all_statuses).group(1))
    assert parse_qs(urlsplit(tab).query, keep_blank_values=True)["report_followup"] == [""]
    assert ">completed.txt</a>" not in client.get("/reports?report=doctor").get_data(as_text=True)
    assert client.get("/reports?report_followup=new&report_followup=invalid").status_code == 400
    assert client.get("/reports?report_priority=missing&report_priority=invalid").status_code == 400


def test_configure_priority_and_followup_values(tmp_path):
    for name, priority in (("original", "Hello"), ("blank", "")):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: November 05, 2026\nPriority: {priority}\n\nTranscript:\nRx.",
            encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    token = webapp._action_token(app, "global", "filter-values")
    record_id = parse_transcript(tmp_path / "original.txt").record_id
    page = client.get("/?date=2026-11-05").get_data(as_text=True)
    config_url = html.unescape(re.search(r'href="([^"]+)">Configure values</a>', page).group(1))
    config = client.get(config_url).get_data(as_text=True)
    assert "Medium" in config and "Hello" in config and "Normal" in config
    assert 'aria-label="Delete priority Normal"' not in config
    assert 'name="priority" value="missing"' not in page
    assert 'name="priority" value="high"' not in page
    assert client.get("/api/transcripts?priority=value:normal").json[0]["filename"] == "blank.txt"

    def change(category, action, value):
        return client.post(config_url, data={
            "csrf_token": token, "category": category, "action": action, "value": value,
        })

    assert client.post(config_url, data={"category": "priority", "action": "delete",
                                        "value": "hello"}).status_code == 400
    assert change("priority", "delete", "normal").status_code == 409
    assert change("priority", "delete", "hello").status_code == 302
    assert {row["voicemail_priority"] for row in client.get("/api/transcripts").json} == {"Normal"}
    assert "Priority: Hello" in (tmp_path / "original.txt").read_text(encoding="utf-8")
    assert client.post(f"/transcript/{record_id}/priority", data={
        "action": "save", "priority": "Hello",
        "priority_token": webapp._action_token(app, record_id, "priority"),
    }).status_code == 409
    assert change("priority", "delete", "high").status_code == 302
    assert 'value="value:high"' not in client.get("/?date=2026-11-05").get_data(as_text=True)
    assert change("priority", "add", "High").status_code == 302
    assert change("priority", "add", "high").status_code == 409

    (tmp_path / "later.txt").write_text(
        "Priority: HELLO\n\nTranscript:\nLater.", encoding="utf-8"
    )
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert {row["voicemail_priority"] for row in restarted.get("/api/transcripts").json} == {"Normal"}
    assert client.post(f"/transcript/{record_id}/priority", data={
        "action": "reset", "priority_token": webapp._action_token(app, record_id, "priority"),
    }).status_code == 302
    assert client.get(f"/transcript/{record_id}").status_code == 200
    assert client.get("/api/transcripts?priority=value:hello").json == []
    assert change("priority", "add", "Hello").status_code == 302
    assert {row["filename"] for row in client.get("/api/transcripts?priority=value:hello").json} == {
        "original.txt", "later.txt",
    }

    assert change("followup", "add", "Awaiting review").status_code == 302
    assert change("followup", "add", "awaiting review").status_code == 409
    assert change("followup", "add", "New").status_code == 409
    config = client.get(config_url).get_data(as_text=True)
    status = re.search(
        r'<input type="hidden" name="value" value="(custom_[0-9a-f]+)">', config
    ).group(1)
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": status, "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    assert "Follow-up: Awaiting review" in client.get(
        "/", query_string={"date": "2026-11-05", "followup": status}
    ).get_data(as_text=True)
    assert "Awaiting review" in client.get(f"/transcript/{record_id}").get_data(as_text=True)
    report = client.get("/reports", query_string={"report_followup": status}).get_data(as_text=True)
    assert ">original.txt</a>" in report and "Follow-up: Awaiting review" in report
    assert change("followup", "delete", status).status_code == 409
    assert change("followup", "delete", "new").status_code == 400
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "new", "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    assert change("followup", "delete", status).status_code == 302
    assert client.get("/api/transcripts", query_string={"followup": status}).status_code == 400


def test_medium_priority_is_not_highlighted(tmp_path):
    for priority in ("Medium", "High"):
        (tmp_path / f"{priority}.txt").write_text(
            f"Voicemail date: November 05, 2026\nPriority: {priority}\n\nTranscript:\nMessage.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/?date=2026-11-05").get_data(as_text=True)
    for priority, css in (("Medium", "transcript"), ("High", "transcript priority-message")):
        record_id = parse_transcript(tmp_path / f"{priority}.txt").record_id
        assert f'class="{css}" id="message-{record_id}"' in page
    assert {row["filename"] for row in client.get("/api/transcripts?priority=high").json} == {
        "High.txt"
    }


@pytest.mark.parametrize(
    ("report", "default_status"),
    [("doctor", "new"), ("front_desk", "new"), ("technician", "technician_required")],
)
def test_clear_report_filters_restores_defaults_and_calendar_context(tmp_path, report, default_status):
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    calendar = {
        "date": "2026-11-05", "priority": ["value:high", "value:normal"],
        "followup": ["new", "completed"],
    }
    page = client.get("/reports", query_string={
        **calendar, "report": report, "report_priority": ["value:high", "value:low"],
        "report_followup": ["in_progress", "completed"], "report_contacts": "include",
        "report_date_from": "2026-11-01", "report_date_to": "2026-11-30",
    }).get_data(as_text=True)
    link = html.unescape(re.search(
        r'<a class="clear-report-filters" href="([^"]+)">Clear filters</a>', page
    ).group(1))
    assert parse_qs(urlsplit(link).query) == {
        "report": [report], "date": [calendar["date"]],
        "priority": calendar["priority"], "followup": calendar["followup"],
    }
    cleared = client.get(link).get_data(as_text=True)
    assert f'name="report_followup" value="{default_status}" checked' in cleared
    assert 'name="report_date_from" value=""' in cleared
    assert 'name="report_date_to" value=""' in cleared
    assert '<option value="exclude" selected>' in cleared
    assert 'name="report_priority" value="value:high" checked' not in cleared


def test_report_followup_selection_replaces_action_list_status_rules(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    for name, status, text in (
        ("new", "new", "Rx"),
        ("progress", "in_progress", "Rx"),
        ("completed", "completed", "Rx"),
        ("plain", "in_progress", "Call back"),
    ):
        path = tmp_path / f"{name}.txt"
        path.write_text(
            f"Voicemail date: November 05, 2026\nPriority: High\n\nTranscript:\n{text}",
            encoding="utf-8",
        )
        record_id = parse_transcript(path).record_id
        assert client.post(f"/transcript/{record_id}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, record_id, "followup"),
        }).status_code == 302

    default = client.get("/reports").get_data(as_text=True)
    tab = html.unescape(re.search(
        r'href="([^"]+)"[^>]*>Technician Actions', default
    ).group(1))
    assert "report_followup" not in parse_qs(urlsplit(tab).query, keep_blank_values=True)
    assert "Technician Actions (0)" in client.get(tab).get_data(as_text=True)
    detail = html.unescape(re.search(r'href="([^"]+)"[^>]*>new.txt</a>', default).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert "report_followup" not in parse_qs(urlsplit(back).query, keep_blank_values=True)

    for report, expected in (
        ("front_desk", {"progress", "plain"}),
        ("technician", set()),
        ("doctor", {"progress"}),
    ):
        page = client.get("/reports", query_string={
            "report": report, "report_followup": "in_progress",
            "report_priority": "value:high", "report_date_from": "2026-11-05",
            "report_date_to": "2026-11-05",
        }).get_data(as_text=True)
        assert {name for name in ("new", "progress", "completed", "plain")
                if f">{name}.txt</a>" in page} == expected

    all_statuses = client.get(
        "/reports?report=doctor&report_followup="
    ).get_data(as_text=True)
    assert ">completed.txt</a>" in all_statuses
    assert ">plain.txt</a>" not in all_statuses
    completed = client.get(
        "/reports?report=doctor&report_followup=completed"
    ).get_data(as_text=True)
    assert ">completed.txt</a>" in completed
    tab = html.unescape(re.search(
        r'href="([^"]+)"[^>]*>Front Desk Actions', completed
    ).group(1))
    assert ">completed.txt</a>" in client.get(tab).get_data(as_text=True)


def test_report_transcript_filter_and_technician_status_are_preserved(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    for name, status, text, metadata in (
        ("tech", "technician_required", "Prescription renewal", ""),
        ("progress", "in_progress", "Rx RENEWAL", ""),
        ("other", "technician_required", "Other prescription", ""),
        ("metadata", "in_progress", "Rx other", "Caller ID: renewal\n"),
    ):
        path = tmp_path / f"{name}.txt"
        path.write_text(f"{metadata}\n\nTranscript:\n{text}", encoding="utf-8")
        record_id = parse_transcript(path).record_id
        assert client.post(f"/transcript/{record_id}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, record_id, "followup"),
        }).status_code == 302
    page = client.get("/reports", query_string={
        "report": "technician", "report_followup": "in_progress", "report_text": "renewAL",
    }).get_data(as_text=True)
    assert ">tech.txt</a>" in page and ">progress.txt</a>" not in page
    assert 'value="technician_required" > Technician Required (required for this report)' in page
    assert "Follow-up: Technician Required" in page
    assert ">other.txt</a>" not in page and ">metadata.txt</a>" not in page
    assert page.index(">Front Desk Actions") < page.index(">Doctor Actions")
    detail = html.unescape(re.search(r'href="([^"]+)"[^>]*>tech.txt</a>', page).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert parse_qs(urlsplit(back).query)["report_text"] == ["renewAL"]
    doctor = html.unescape(re.search(r'href="([^"]+)"[^>]*>Doctor Actions', page).group(1))
    doctor_page = client.get(doctor).get_data(as_text=True)
    assert ">progress.txt</a>" in doctor_page and ">tech.txt</a>" not in doctor_page
    assert "Follow-up: In progress" in doctor_page

    for selected in ("", "technician_required", ["in_progress", "technician_required"]):
        filtered = client.get("/reports", query_string={
            "report": "technician", "report_followup": selected, "report_text": "renewAL",
        }).get_data(as_text=True)
        assert ">tech.txt</a>" in filtered and ">progress.txt</a>" not in filtered
        assert "Technician Actions (1)" in filtered


def test_saved_report_results_keep_membership_and_live_updates(tmp_path):
    path = tmp_path / "message.txt"
    path.write_text(
        "Voicemail date: November 05, 2026\nCaller ID: 4165550101\nPriority: High\n\n"
        "Transcript:\nRx refill.", encoding="utf-8",
    )
    (tmp_path / "other.txt").write_text(
        "Voicemail date: November 05, 2026\n\nTranscript:\nNot a prescription.",
        encoding="utf-8",
    )
    record = parse_transcript(path)
    CallHistory(str(tmp_path)).save_business_lines({"Autoattendant": "9055550100"})
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    followup_token = webapp._action_token(app, record.record_id, "followup")
    client.post(f"/transcript/{record.record_id}/followup", data={
        "status": "new", "followup_token": followup_token,
    })
    report = client.get(
        "/reports?report=doctor&report_followup=new&report_text=refill&date=2026-10-01"
    ).get_data(as_text=True)
    form = re.search(
        r'<form class="save-result" method="post" action="([^"]+)">(.*?)</form>', report, re.S
    )
    assert form is not None
    ids = re.findall(r'name="record_id" value="([^"]+)"', form.group(2))
    assert ids == [record.record_id]
    save_url = html.unescape(form.group(1))
    token = webapp._action_token(app, "global", "save-report-result")
    payload = {
        "csrf_token": token, "result_name": "Morning", "report": "doctor", "record_id": ids,
    }
    assert client.post(save_url, data={**payload, "csrf_token": "wrong"}).status_code == 400
    assert client.post(save_url, data={**payload, "result_name": ""}).status_code == 400
    assert client.post(save_url, data={**payload, "record_id": ["0" * 16]}).status_code == 409
    response = client.post(save_url, data=payload)
    assert response.status_code == 302
    original_url = response.location
    original = client.get(original_url).get_data(as_text=True)
    assert re.search(r"Morning — \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", original)
    assert "Saved priority: High" in original and "Saved follow-up: New" in original
    assert "Rx refill." in original and "other.txt" not in original

    def link(page, label):
        match = re.search(rf'href="([^"]+)"[^>]*>{re.escape(label)}</a>', page)
        assert match is not None
        return html.unescape(match.group(1))

    messages = client.get(link(original, "Manage follow-up")).get_data(as_text=True)
    caller_messages = client.get(link(messages, "View caller's messages")).get_data(as_text=True)
    messages = client.get(link(caller_messages, "Back to calendar")).get_data(as_text=True)
    history = client.get(link(messages, "Call history")).get_data(as_text=True)
    messages = client.get(link(history, "← Back to transcripts")).get_data(as_text=True)
    assert urlsplit(link(messages, "← Back to reports")).path == urlsplit(original_url).path
    followup_url = html.unescape(re.search(
        r'<form method="post" action="([^"]+/followup[^"]*)">', messages
    ).group(1))
    response = client.post(followup_url, data={
        "status": "completed", "note": "Reviewed", "followup_token": followup_token,
    })
    messages = client.get(response.location).get_data(as_text=True)
    priority_url = html.unescape(re.search(
        r'<form class="priority-editor" method="post" action="([^"]+)"', messages
    ).group(1))
    response = client.post(priority_url, data={
        "priority_token": webapp._action_token(app, record.record_id, "priority"),
        "return_to": "index", "action": "save", "priority_choice": "value:Low",
    })
    messages = client.get(response.location).get_data(as_text=True)
    restored_url = link(messages, "← Back to reports")
    assert urlsplit(restored_url).path == urlsplit(original_url).path
    assert urlsplit(restored_url).fragment == f"message-{record.record_id}"
    original = client.get(restored_url).get_data(as_text=True)
    report_back = urlsplit(link(original, "← Back to reports"))
    assert report_back.path == "/reports"
    assert parse_qs(report_back.query)["report_followup"] == ["new"]
    assert parse_qs(report_back.query)["report_text"] == ["refill"]
    assert parse_qs(report_back.query)["date"] == ["2026-10-01"]
    assert "Saved priority: High" in original and "Saved follow-up: New" in original
    assert "Current priority: Low" in original and "Current follow-up: Completed" in original
    assert "No messages match this report." in client.get(
        "/reports?report=doctor&report_followup=new&report_text=refill"
    ).get_data(as_text=True)

    update_url = html.unescape(re.search(
        r'<form method="post" action="([^"]+/update[^"]*)">', original
    ).group(1))
    updated = client.post(update_url, data={"csrf_token": token})
    assert updated.status_code == 302 and updated.location != original_url
    updated_url = updated.location
    version = client.get(updated_url).get_data(as_text=True)
    assert "Saved priority: Low" in version and "Saved follow-up: Completed" in version
    assert "Saved follow-up note: Reviewed" in version and "Rx refill." in version
    assert "Saved follow-up: New" in client.get(original_url).get_data(as_text=True)

    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/reports").get_data(as_text=True)
    assert "Saved results (2)" in page
    assert "Saved follow-up: New" in client.get(original_url).get_data(as_text=True)
    assert "Saved follow-up: Completed" in client.get(updated_url).get_data(as_text=True)
    path.unlink()
    unavailable = client.get(updated_url).get_data(as_text=True)
    assert "live message is no longer available" in unavailable and "Rx refill." in unavailable
    update_url = html.unescape(re.search(
        r'<form method="post" action="([^"]+/update[^"]*)">', unavailable
    ).group(1))
    token = webapp._action_token(client.application, "global", "save-report-result")
    new_version = client.post(update_url, data={"csrf_token": token})
    assert "Rx refill." in client.get(new_version.location).get_data(as_text=True)
    result_id = urlsplit(original_url).path.rsplit("/", 1)[-1]
    delete_url = f"/reports/results/{result_id}/delete"
    assert client.post(delete_url, data={"csrf_token": "wrong"}).status_code == 400
    delete_token = webapp._action_token(client.application, "global", "delete-report-result")
    assert client.post(delete_url, data={"csrf_token": delete_token}).status_code == 302
    assert client.get(original_url).status_code == 404
    assert "Saved follow-up: Completed" in client.get(updated_url).get_data(as_text=True)


def test_saved_report_results_support_empty_lists_and_validate_ids(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    token = webapp._action_token(app, "global", "save-report-result")
    payload = {"csrf_token": token, "result_name": "Empty", "report": "doctor"}
    assert app.test_client().post("/reports/results", data=payload).status_code == 302
    for invalid_ids in (["bad"], ["0" * 16, "0" * 16]):
        assert client.post("/reports/results", data={
            **payload, "record_id": invalid_ids,
        }).status_code == 400
    response = client.post("/reports/results", data=payload)
    assert response.status_code == 302
    page = client.get(response.location).get_data(as_text=True)
    assert "No messages were in this saved result." in page
    update_url = html.unescape(re.search(
        r'<form method="post" action="([^"]+/update[^"]*)">', page
    ).group(1))
    assert client.post(update_url, data={"csrf_token": "wrong"}).status_code == 400
    version = client.post(update_url, data={"csrf_token": token})
    assert version.status_code == 302
    assert "No messages were in this saved result." in client.get(version.location).get_data(as_text=True)
    assert client.get("/reports/results/999999").status_code == 404


def test_saved_report_results_accept_large_message_lists(tmp_path):
    for index in range(650):
        (tmp_path / f"message-{index:04}.txt").write_text(
            "\nTranscript:\nRx refill.", encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/reports?report=doctor&report_followup=").get_data(as_text=True)
    form = re.search(
        r'<form class="save-result" method="post" action="([^"]+)">(.*?)</form>', page, re.S
    )
    assert form is not None
    ids = re.findall(r'name="record_id" value="([^"]+)"', form.group(2))
    assert len(ids) == 650
    response = client.post(html.unescape(form.group(1)), data={
        "csrf_token": webapp._action_token(app, "global", "save-report-result"),
        "result_name": "Large", "report": "doctor", "record_id": ids,
    })
    assert response.status_code == 302
    saved = client.get(response.location).get_data(as_text=True)
    assert "650 messages" in saved
    assert saved.count('class="message"') == 650


def test_saved_report_presets_survive_restart_and_can_be_replaced_and_deleted(tmp_path):
    (tmp_path / "message.txt").write_text(
        "Voicemail date: November 05, 2026\nPriority: High\n\nTranscript:\nRx renewal",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(tmp_path / "message.txt").record_id
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "new", "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    payload = {
        "csrf_token": webapp._action_token(app, "global", "save-report"),
        "saved_report_name": "Morning", "report": "doctor",
        "report_priority": ["value:high", "value:normal"],
        "report_followup": ["", "new", "in_progress"],
        "report_date_from": "2026-11-01", "report_date_to": "2026-11-30",
        "report_contacts": "include", "report_text": "renewal",
    }
    assert client.post("/reports/save", data={**payload, "csrf_token": "wrong"}).status_code == 400
    assert client.post("/reports/save", data={**payload, "report_followup": "invalid"}).status_code == 400
    assert client.post("/reports/save?date=2026-10-01", data=payload).status_code == 302
    assert client.post("/reports/save", data={
        **payload, "saved_report_name": "Second", "report": "technician",
        "report_followup": "", "report_text": "different",
    }).status_code == 302
    restarted = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(restarted)
    page = client.get("/reports?date=2026-10-01").get_data(as_text=True)
    assert "<label>Report Name" in page
    saved_url = html.unescape(re.search(r'href="([^"]+)">Morning</a>', page).group(1))
    opened = client.get(saved_url, follow_redirects=True)
    assert b">message.txt</a>" in opened.data
    assert b'name="saved_report_name" maxlength="100" value="Morning"' in opened.data
    values = parse_qs(urlsplit(opened.request.url).query, keep_blank_values=True)
    assert values["report"] == ["doctor"]
    assert values["report_priority"] == ["value:high", "value:normal"]
    assert values["report_followup"] == ["new", "in_progress"]
    assert values["report_text"] == ["renewal"] and values["date"] == ["2026-10-01"]
    assert values["report_date_from"] == ["2026-11-01"]
    assert values["report_date_to"] == ["2026-11-30"]
    assert values["report_contacts"] == ["include"]
    second_url = html.unescape(re.search(r'href="([^"]+)">Second</a>', page).group(1))
    second = client.get(second_url, follow_redirects=True)
    second_values = parse_qs(urlsplit(second.request.url).query, keep_blank_values=True)
    assert second_values["report"] == ["technician"]
    assert second_values["report_followup"] == [""]
    assert second_values["report_text"] == ["different"]
    detail = html.unescape(re.search(
        r'href="([^"]+)"[^>]*>message.txt</a>', opened.get_data(as_text=True)
    ).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert parse_qs(urlsplit(back).query)["saved_report_name"] == ["Morning"]
    payload["csrf_token"] = webapp._action_token(restarted, "global", "save-report")
    assert client.post("/reports/save", data={
        **payload, "saved_report_name": "morning", "report_text": "different",
    }).status_code == 302
    page = client.get("/reports").get_data(as_text=True)
    assert "Load existing reports (2)" in page
    assert b">message.txt</a>" not in client.get(saved_url, follow_redirects=True).data
    report_id = int(urlsplit(saved_url).path.rsplit("/", 1)[-1])
    assert client.post(f"/reports/saved/{report_id}/delete", data={
        "csrf_token": "wrong",
    }).status_code == 400
    assert client.post(f"/reports/saved/{report_id}/delete", data={
        "csrf_token": webapp._action_token(restarted, "global", "delete-report"),
    }).status_code == 302
    assert client.get(saved_url).status_code == 404
    assert "Load existing reports (1)" in client.get("/reports").get_data(as_text=True)
    assert client.post("/reports/save", data={**payload, "saved_report_name": "Third"}).status_code == 302
    assert client.get(saved_url).status_code == 404


def test_loading_saved_report_applies_filters_and_confirms_selection(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    for name, priority, status, date, text in (
        ("match", "High", "new", "November 05, 2026", "Rx renewal"),
        ("wrong_priority", "Normal", "new", "November 05, 2026", "Rx renewal"),
        ("wrong_status", "High", "completed", "November 05, 2026", "Rx renewal"),
        ("wrong_date", "High", "new", "October 05, 2026", "Rx renewal"),
        ("wrong_text", "High", "new", "November 05, 2026", "Rx other"),
    ):
        path = tmp_path / f"{name}.txt"
        path.write_text(
            f"Voicemail date: {date}\nPriority: {priority}\n\nTranscript:\n{text}",
            encoding="utf-8",
        )
        record_id = parse_transcript(path).record_id
        assert client.post(f"/transcript/{record_id}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, record_id, "followup"),
        }).status_code == 302

    assert client.post("/reports/save", data={
        "csrf_token": webapp._action_token(app, "global", "save-report"),
        "saved_report_name": "Review", "report": "front_desk",
        "report_priority": "value:high", "report_followup": ["", "new"],
        "report_date_from": "2026-11-01", "report_date_to": "2026-11-30",
        "report_contacts": "include", "report_text": "renewal",
    }).status_code == 302
    page = client.get("/reports").get_data(as_text=True)
    saved_url = html.unescape(re.search(r'href="([^"]+)">Review</a>', page).group(1))
    opened = client.get(saved_url, follow_redirects=True).get_data(as_text=True)
    assert 'Loaded report "Review" and applied its saved filters.' in html.unescape(opened)
    assert 'aria-current="page">Front Desk Actions (1)</a>' in opened
    assert 'name="report_priority" value="value:high" checked' in opened
    assert 'name="report_followup" value="new" checked' in opened
    assert 'name="report_date_from" value="2026-11-01"' in opened
    assert 'name="report_date_to" value="2026-11-30"' in opened
    assert '<option value="include" selected>' in opened
    assert 'name="report_text" maxlength="1000" value="renewal"' in opened
    assert ">match.txt</a>" in opened
    for name in ("wrong_priority", "wrong_status", "wrong_date", "wrong_text"):
        assert f">{name}.txt</a>" not in opened


def test_front_desk_report_excludes_later_reception_contacts(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    names = (
        "incoming", "outgoing", "transfer", "missed", "voicemail", "same_minute",
        "before", "other_line", "no_time", "second_message", "no_caller",
        "ambiguous", "transfer_voicemail", "unknown_duration", "outgoing_missed",
    )
    for index, name in enumerate(names):
        caller = "" if name == "no_caller" else f"41655501{index:02d}"
        if name == "second_message":
            caller = "4165550100"
        time = "" if name == "no_time" else (
            "9:04 AM" if name == "second_message" else "9:00 AM"
        )
        (tmp_path / f"{name}.txt").write_text(
            f"Caller ID: {caller}\nVoicemail date: December 21, 2026\n"
            f"Voicemail time: {time}\n\nTranscript:\nRx message.",
            encoding="utf-8",
        )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    after = {"Start time": "2026-Dec-21 09:02:00 EST",
             "End time": "2026-Dec-21 09:03:00 EST"}
    store.import_csv(_call_csv(
        {**after, "Caller": "4165550100", "Receiving number": "9055550101"},
        {**after, "Caller": "9055550101", "Receiving number": "4165550101",
         "Calling/Receiving": "Calling"},
        {**after, "Caller": "4165550102", "Receiving number": "9055550100"},
        {**after, "Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:02:10 EST"},
        {**after, "Caller": "4165550103", "Receiving number": "9055550101",
         "Call duration": "00:00:00"},
        {"Caller": "4165550104", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 09:05:00 EST", "End time": "2026-Dec-21 09:06:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 09:05:00 EST", "End time": "2026-Dec-21 09:06:00 EST"},
        {"Caller": "4165550105", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 09:00:30 EST", "End time": "2026-Dec-21 09:01:00 EST"},
        {"Caller": "4165550106", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 08:58:00 EST", "End time": "2026-Dec-21 08:59:00 EST"},
        {**after, "Caller": "4165550107", "Receiving number": "9055550199"},
        {**after, "Caller": "4165550108", "Receiving number": "9055550101"},
        {"Caller": "4165550111", "Receiving number": "9055550100",
         "Start time": "2026-Dec-21 09:07:00 EST", "End time": "2026-Dec-21 09:08:00 EST"},
        {"Caller": "4165550199", "Receiving number": "9055550100",
         "Start time": "2026-Dec-21 09:07:00 EST", "End time": "2026-Dec-21 09:08:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 09:07:10 EST", "End time": "2026-Dec-21 09:08:00 EST"},
        {"Caller": "4165550112", "Receiving number": "9055550100",
         "Start time": "2026-Dec-21 09:09:00 EST", "End time": "2026-Dec-21 09:10:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 09:09:10 EST", "End time": "2026-Dec-21 09:10:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail", "Calling/Receiving": "Calling",
         "Start time": "2026-Dec-21 09:09:10 EST", "End time": "2026-Dec-21 09:10:00 EST"},
        {**after, "Caller": "4165550113", "Receiving number": "9055550101",
         "Call duration": ""},
        {**after, "Caller": "9055550101", "Receiving number": "4165550114",
         "Calling/Receiving": "Calling", "Call duration": "00:00:00"},
    ))

    def report_names(page):
        return {name for name in names if f">{name}.txt</a>" in page}

    statuses = {row["filename"][:-4]: row["followup_status"]
                for row in client.get("/api/transcripts").json}
    assert statuses["incoming"] == statuses["transfer"] == "patient_called_reception"
    assert statuses["outgoing"] == "called_patient"
    for name in ("missed", "voicemail", "same_minute", "before", "other_line",
                 "no_time", "second_message", "no_caller", "ambiguous",
                 "transfer_voicemail", "unknown_duration"):
        assert statuses[name] == "new"
    url = "/reports?report=front_desk&report_followup="
    page = client.get(url).get_data(as_text=True)
    assert report_names(page) == set(names) - {"incoming", "outgoing", "transfer"}
    assert 'value="exclude" selected' in page
    default = client.get("/reports?report=front_desk").get_data(as_text=True)
    assert ">incoming.txt</a>" not in default and ">missed.txt</a>" in default
    included = client.get(url + "&report_contacts=include").get_data(as_text=True)
    assert report_names(included) == set(names)
    assert "Reception contacts: Included" in included
    detail = html.unescape(re.search(r'href="([^"]+)"[^>]*>incoming.txt</a>', included).group(1))
    detail_page = client.get(detail).get_data(as_text=True)
    back = html.unescape(re.search(r'href="([^"]+)">← Back to reports</a>', detail_page).group(1))
    assert parse_qs(urlsplit(back).query, keep_blank_values=True)["report_contacts"] == ["include"]
    assert report_names(client.get("/reports?report=doctor&report_followup=").get_data(
        as_text=True
    )) == set(names)
    record_id = parse_transcript(tmp_path / "incoming.txt").record_id
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "technician_required",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    for contacts in ("include", "exclude"):
        assert report_names(client.get(
            f"/reports?report=technician&report_followup=&report_contacts={contacts}"
        ).get_data(as_text=True)) == {"incoming"}
    assert client.get(url + "&report_contacts=invalid").status_code == 400


def test_front_desk_report_explains_missing_call_data(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550100\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 8:00 AM\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    page = client.get("/reports?report=front_desk").get_data(as_text=True)
    assert "Configure a receptionist line" in page and "No call records have been imported" in page
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv({"Receiving number": "9055550101"}))
    page = client.get("/reports?report=front_desk").get_data(as_text=True)
    assert ">message.txt</a>" in page and "Configure a receptionist line" in page
    store.save_business_lines({"Receptionist": "9055550101"})
    assert ">message.txt</a>" not in client.get(
        "/reports?report=front_desk"
    ).get_data(as_text=True)


@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
def test_reception_matching_reuses_classification_until_call_history_changes(
    tmp_path, monkeypatch, journal_mode,
):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Receptionist": "9055550101"})
    with sqlite3.connect(store.path) as db:
        db.execute(f"PRAGMA journal_mode = {journal_mode}").fetchone()
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    store.import_csv(_call_csv({
        "Caller": "4165550199", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    }))
    original = CallHistory._classify_calls
    calls = []

    def classify(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(CallHistory, "_classify_calls", staticmethod(classify))
    assert b"Message." in client.get("/?date=2026-12-21").data
    assert len(calls) == 1
    assert b"message.txt" in client.get("/reports?report=front_desk&report_followup=").data
    assert b"Message." in client.get("/?date=2026-12-21").data
    assert len(calls) == 1

    store.import_csv(_call_csv({
        "Caller": "4165550101", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    }))
    assert client.get("/api/transcripts").json[0]["followup_status"] == "patient_called_reception"
    assert b">message.txt</a>" not in client.get(
        "/reports?report=front_desk&report_followup="
    ).data
    assert len(calls) == 2
    (tmp_path / "another.txt").write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nAnother message.", encoding="utf-8"
    )
    assert {row["followup_status"] for row in client.get("/api/transcripts").json} == {
        "patient_called_reception",
    }
    assert len(calls) == 2
    with sqlite3.connect(store.path) as db:
        db.execute(
            """UPDATE calls SET data = json_set(data, '$."Call duration"', '00:00:00')
               WHERE caller_number = '4165550101'"""
        )
    assert b">message.txt</a>" in client.get(
        "/reports?report=front_desk&report_followup="
    ).data
    assert len(calls) == 3
    store.save_business_lines({"Receptionist": "9055550199"})
    client.get("/reports?report=front_desk&report_followup=")
    assert len(calls) == 4


def test_reception_matching_does_not_cache_when_snapshot_version_changes(tmp_path, monkeypatch):
    index = webapp.TranscriptIndex(str(tmp_path))
    index.count()
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Receptionist": "9055550101"})
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    store.import_csv(_call_csv({"Caller": "4165550199", "Receiving number": "9055550101"}))
    original_version = index._call_history_version
    original_classify = CallHistory._classify_calls
    versions = []
    classifications = []

    def version(path):
        identity, value = original_version(path)
        versions.append(1)
        return identity, value + 1 if len(versions) == 2 else value

    def classify(*args, **kwargs):
        classifications.append(1)
        return original_classify(*args, **kwargs)

    monkeypatch.setattr(index, "_call_history_version", version)
    monkeypatch.setattr(CallHistory, "_classify_calls", staticmethod(classify))
    assert index.count() == 1
    assert len(classifications) == 1
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(lambda _: index.count(), range(2))) == [1, 1]
    assert len(classifications) == 2


def test_insights_shows_selected_period_and_preserves_navigation(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    assert app.test_client().get("/insights").status_code == 302
    client = _logged_in(app)
    index = client.get("/?date=2026-11-05&sort=oldest").get_data(as_text=True)
    assert index.index(">Metrics</a>") < index.index(">Insights</a>") < index.index(">Settings</a>")
    link = re.search(r'href="([^"]+)">Insights</a>', index)
    assert link is not None
    insight_url = html.unescape(link.group(1))
    empty = client.get(insight_url).get_data(as_text=True)
    assert "Not configured" in empty
    assert "No call records have been imported" in empty

    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101", "Fax": "9055550102"},
        {"number": "9055550100", "activation_date": "2026-04-27"},
    )
    store.import_csv(_call_csv(
        {"Start time": "2026-Dec-21 23:59:30 EST", "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:10 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "voicemail",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:30 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "4165550101", "Start time": "2026-Dec-22 09:00:00 EST",
         "End time": "2026-Dec-22 09:01:00 EST"},
        {"Receiving number": "9055550102", "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "9055550102", "Receiving number": "4165550103",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 10:00:00 EST",
         "End time": "2026-Dec-22 10:01:00 EST"},
        {"Receiving number": "9055550102", "Start time": "2026-Dec-23 10:00:00 EST",
         "End time": "2026-Dec-23 10:01:00 EST"},
    ))
    for name, metadata in (
        ("included", "Voicemail date: December 21, 2026"),
        ("excluded", "Voicemail date: December 23, 2026"),
        ("undated", ""),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"{metadata}\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    page = client.get(
        insight_url + "&from_date=2026-12-21&to_date=2026-12-22"
    ).get_data(as_text=True)
    for label, count in (
        ("Incoming main line", 2), ("To receptionist", 1),
        ("To voicemail", 1), ("Fax-line calls", 2),
    ):
        assert re.search(
            rf'<div class="card-label">{label}</div>\s*<span class="card-number">{count}</span>',
            page,
        )
    assert re.search(r'Transcribed voicemails:\s*<strong>1</strong>', page)
    assert "9055550100 → 9055550101" in page
    assert "9055550101 → voicemail" in page
    assert "Possible match" in page
    assert 'name="from_date" value="2026-12-21"' in page
    assert 'name="to_date" value="2026-12-22"' in page
    back = re.search(r'href="([^"]+)">← Back to messages</a>', page)
    assert back is not None
    back_args = parse_qs(urlsplit(html.unescape(back.group(1))).query)
    assert back_args["date"] == ["2026-11-05"]
    assert back_args["sort"] == ["oldest"]
    history_link = re.search(r'href="([^"]+)">Call history</a>', page)
    assert history_link is not None
    history_args = parse_qs(urlsplit(html.unescape(history_link.group(1))).query)
    assert history_args["return_date"] == ["2026-11-05"]
    assert history_args["return_sort"] == ["oldest"]
    history_page = client.get(html.unescape(history_link.group(1))).get_data(as_text=True)
    assert "date=2026-11-05" in history_page
    assert "sort=oldest" in history_page

    one_day = client.get(
        "/insights?from_date=2026-12-21&to_date=2026-12-21"
    ).get_data(as_text=True)
    assert re.search(r'<div class="card-label">Incoming main line</div>\s*'
                     r'<span class="card-number">1</span>', one_day)
    assert re.search(r'<div class="card-label">To voicemail</div>\s*'
                     r'<span class="card-number">0</span>', one_day)
    assert "9055550101 → voicemail" in one_day


@pytest.mark.parametrize("query", (
    "from_date=bad&to_date=2026-12-22",
    "from_date=2026-12-23&to_date=2026-12-22",
    "from_date=2026-12-21",
))
def test_insights_rejects_invalid_date_ranges(tmp_path, query):
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert client.get(f"/insights?{query}").status_code == 400


def test_restored_data_preserves_voicemails_followup_and_call_history(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    transcript = source / "message.txt"
    transcript.write_text(
        "Voicemail date: November 05, 2026\nCaller ID: 4165550101\n\n"
        "Transcript:\nMessage.",
        encoding="utf-8",
    )
    store = CallHistory(str(source))
    store.import_csv(_call_csv({"Caller": "4165550101"}))
    queue = GmailJobQueue(source / ".gmail-history.jobs.sqlite3")
    queue.enqueue("history", "123")
    app = create_app(str(source), "admin", "secret")
    client = _logged_in(app)
    record = parse_transcript(transcript)
    assert client.post(f"/transcript/{record.record_id}/followup", data={
        "followup_token": webapp._action_token(app, record.record_id, "followup"),
        "status": "in_progress", "note": "Call back.",
    }).status_code == 302
    archive = tmp_path / "backup.zip"
    create_backup(source, archive)
    restored = tmp_path / "restored"
    restore_backup(archive, restored)

    client = _logged_in(create_app(str(restored), "admin", "secret"))
    page = client.get("/?date=2026-11-05").data
    assert b"Message." in page
    assert b"Follow-up: In progress" in page
    assert b"Call back." in page
    assert b"1 imported calls" in client.get("/calls?phone=4165550101").data
    assert GmailJobQueue(restored / ".gmail-history.jobs.sqlite3").claim(10**12) is not None


@pytest.mark.parametrize("number", ("not-a-number", "123", "   ", "<script>"))
def test_call_history_invalid_phone_shows_inline_error(tmp_path, number):
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    response = client.get("/calls", query_string={
        "phone": number, "call_sort": "oldest",
        "return_date": "2026-11-05", "return_sort": "oldest",
    })
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    assert "<h1>Call history</h1>" in page
    assert f'value="{html.escape(number)}"' in page
    assert 'aria-invalid="true"' in page
    assert 'aria-describedby="phone-error"' in page
    assert 'id="phone-error" role="alert">Enter a valid phone number.</' in page
    assert 'name="call_sort" value="oldest"' in page
    assert 'name="return_date" value="2026-11-05"' in page
    assert 'name="return_sort" value="oldest"' in page
    assert "Results for" not in page
    assert "Import Bell call records" in page
    assert "Business lines" in page
    corrected = client.get("/calls?phone=4165550101").get_data(as_text=True)
    assert "Results for 4165550101" in corrected
    assert 'id="phone-error"' not in corrected


def test_call_history_search_and_voicemail_links(tmp_path):
    (tmp_path / "message.txt").write_text(
        "Caller ID: +1 (416) 555-0101\n"
        "Extracted phone: 4165550103\n"
        "Voicemail date: December 21, 2026\nVoicemail time: 09:30 AM\n\n"
        "Transcript:\nA voicemail.",
        encoding="utf-8",
    )
    (tmp_path / "other.txt").write_text(
        "Caller ID: 4165550102\nExtracted phone: 9055550100\n\nTranscript:\nOther.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    anonymous = app.test_client()
    assert anonymous.get("/calls").status_code == 302
    assert anonymous.post("/calls/import").status_code == 302
    client = _logged_in(app)
    token = webapp._action_token(app, "global", "import-calls")
    contents = _call_csv(
        {"Caller": "4165550101"},
        {"Caller": "4165550102", "Start time": "2026-Dec-21 10:00:00 EST"},
        {"Caller": "4165550103"},
    )
    assert client.post("/calls/import", data={
        "csrf_token": "wrong", "csv": (io.BytesIO(contents), "calls.csv"),
    }).status_code == 400
    response = client.post("/calls/import", data={
        "csrf_token": token, "csv": (io.BytesIO(contents), "calls.csv"),
    }, follow_redirects=True)
    assert b"Imported 3 new call records" in response.data
    response = client.get("/calls?phone=%2B1+416-555-0101")
    assert b"4165550101" in response.data
    assert b"4165550102" not in response.data
    assert b"Voicemail" in response.data
    assert re.search(
        r"<td>Voicemail</td>\s*<td>[^<]*</td>\s*<td>—</td>\s*<td>Receiving</td>",
        response.get_data(as_text=True),
    )
    assert b"Matched by Caller ID (possible match)" in response.data
    assert b"Matched by transcript phone (possible match)" in client.get(
        "/calls?phone=4165550103"
    ).data
    assert client.get("/calls?phone=4165550102").data.count(b"<td>Voicemail</td>") == 1
    assert client.get("/calls?phone=4165550104").data.count(b"No matching calls") == 1
    assert client.get("/calls?phone=not-a-number").status_code == 400

    record = parse_transcript(tmp_path / "message.txt")
    detail = client.get(f"/transcript/{record.record_id}")
    assert b"Configure business lines" in detail.data
    token = webapp._action_token(app, "global", "business-lines")
    assert client.post("/calls/business-lines", data={
        "csrf_token": token, "Autoattendant": "9055550100",
        "Receptionist": "9055550101", "Fax": "9055550102",
    }).status_code == 302
    detail = client.get(f"/transcript/{record.record_id}")
    assert b"View full call history" in detail.data
    assert b"4165550101" in detail.data
    assert b"Transcript phone: 4165550103" in detail.data
    assert b"4165550102" not in detail.data
    other = parse_transcript(tmp_path / "other.txt")
    assert webapp._call_history_number(other, {"Autoattendant": "9055550100"}) == "4165550102"
    assert b"Call history" in client.get("/").data
    restarted_client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert b"4165550101" in restarted_client.get("/calls?phone=4165550101").data
    assert b"View full call history" in restarted_client.get(
        f"/transcript/{record.record_id}"
    ).data


@pytest.mark.parametrize("sort_order", ["newest", "oldest"])
def test_call_history_suppresses_unique_incoming_call_for_voicemail(tmp_path, sort_order):
    (tmp_path / "message.txt").write_text(
        "Caller ID: +1 (416) 555-0101\n"
        "Voicemail date: December 21, 2026\nVoicemail time: 09:30 AM\n\n"
        "Transcript:\nMessage.",
        encoding="utf-8",
    )
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 09:29:45 EST", "End time": "2026-Dec-21 09:31:00 EST"},
        {"Caller": "4165550101", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 10:00:00 EST", "End time": "2026-Dec-21 10:01:00 EST"},
        {"Caller": "9055550101", "Receiving number": "4165550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:30:10 EST",
         "End time": "2026-Dec-21 09:30:50 EST"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get(
        "/calls", query_string={"phone": "4165550101", "call_sort": sort_order}
    ).get_data(as_text=True)
    assert "2026-Dec-21 09:29:45 EST" not in page
    assert "2026-Dec-21 10:00:00 EST" in page
    assert "2026-Dec-21 09:30:10 EST" in page
    assert page.count("<td>Voicemail</td>") == 1
    assert len(store.search("4165550101")) == 3


@pytest.mark.parametrize("ambiguity", ["calls", "voicemails"])
def test_call_history_keeps_ambiguous_voicemail_calls(tmp_path, ambiguity):
    message = (
        "Caller ID: 4165550101\n"
        "Voicemail date: December 21, 2026\nVoicemail time: 09:30 AM\n\n"
        "Transcript:\nMessage."
    )
    (tmp_path / "message.txt").write_text(message, encoding="utf-8")
    if ambiguity == "voicemails":
        (tmp_path / "other.txt").write_text(message, encoding="utf-8")
    store = CallHistory(str(tmp_path))
    incoming = {"Caller": "4165550101", "Receiving number": "9055550101",
                "Start time": "2026-Dec-21 09:30:20 EST",
                "End time": "2026-Dec-21 09:31:00 EST"}
    calls = [incoming]
    if ambiguity == "calls":
        calls.append({**incoming, "Start time": "2026-Dec-21 09:30:30 EST"})
    store.import_csv(_call_csv(*calls))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    for call in calls:
        assert call["Start time"] in page


def test_call_history_suppresses_transferred_call_crossing_midnight(tmp_path):
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\n"
        "Voicemail date: December 22, 2026\nVoicemail time: 12:00 AM\n\n"
        "Transcript:\nMessage.",
        encoding="utf-8",
    )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Start time": "2026-Dec-21 23:59:30 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "4165550101", "Start time": "2026-Dec-22 00:00:15 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-22 00:00:15 EST",
         "End time": "2026-Dec-22 00:01:00 EST"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    assert "<td>Call</td>" not in page
    assert page.count("<td>Voicemail</td>") == 1
    assert len(store.search("4165550101")) == 1


def test_call_history_matches_call_starting_at_end_of_voicemail_minute(tmp_path):
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\n"
        "Voicemail date: December 21, 2026\nVoicemail time: 09:30 AM\n\n"
        "Transcript:\nMessage.",
        encoding="utf-8",
    )
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv({
        "Caller": "4165550101", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:30:59 EST", "End time": "2026-Dec-21 09:31:30 EST",
    }))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    assert "<td>Call</td>" not in page
    assert page.count("<td>Voicemail</td>") == 1


def test_call_history_does_not_match_voicemails_without_caller_or_recorded_time(tmp_path):
    messages = [
        "Caller ID: 4165550102\nExtracted phone: 4165550101\n"
        "Voicemail date: December 21, 2026\nVoicemail time: 09:30 AM",
        "Caller ID: 4165550101\nReceived date: 2026-12-21 09:30:00",
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\nVoicemail time: invalid",
    ]
    for index, message in enumerate(messages):
        (tmp_path / f"message-{index}.txt").write_text(
            message + "\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv({
        "Caller": "4165550101", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:30:00 EST", "End time": "2026-Dec-21 09:31:00 EST",
    }))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    assert "2026-Dec-21 09:30:00 EST" in page


@pytest.mark.parametrize("source", ["local", "gmail", "outside"])
def test_call_history_displays_voicemail_recording_duration(tmp_path, monkeypatch, source):
    audio = tmp_path / "message-123-voicemail.wav"
    with wave.open(str(audio), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b"\0\0" * 10000)
    transcript_directory = tmp_path
    if source in ("gmail", "outside"):
        contents = audio.read_bytes()
        if source == "gmail":
            audio.unlink()
        else:
            transcript_directory = tmp_path / "transcripts"
            transcript_directory.mkdir()
        monkeypatch.setattr(webapp, "create_gmail_service", lambda **kwargs: object())
        monkeypatch.setattr(
            webapp, "get_message_attachment",
            lambda service, message_id, filename: contents,
        )
    (transcript_directory / "message.txt").write_text(
        f"Source file: {audio}\nGmail message ID: message-123\n"
        "Caller ID: 4165550101\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    app = create_app(str(transcript_directory), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    match = re.search(r'<td>Receiving</td>\s*<td data-duration-url="([^"]+)">', page)
    assert match is not None
    assert app.test_client().get(html.unescape(match.group(1))).status_code == 302
    response = client.get(html.unescape(match.group(1)))
    assert response.status_code == 200
    assert response.json == {"duration": "00:00:02"}


def test_call_history_shows_unavailable_when_voicemail_audio_cannot_be_read(tmp_path, monkeypatch):
    audio = tmp_path / "message-456-voicemail.wav"
    (tmp_path / "message.txt").write_text(
        f"Source file: {audio}\nGmail message ID: message-456\n"
        "Caller ID: 4165550101\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "create_gmail_service", lambda **kwargs: object())
    monkeypatch.setattr(
        webapp, "get_message_attachment",
        lambda service, message_id, filename: None,
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    match = re.search(r'<td>Receiving</td>\s*<td data-duration-url="([^"]+)">', page)
    assert match is not None
    assert client.get(html.unescape(match.group(1))).status_code == 404


def test_call_history_reports_unavailable_audio_probe(tmp_path, monkeypatch, caplog):
    audio = tmp_path / "voicemail.wav"
    audio.write_bytes(b"recording")
    (tmp_path / "message.txt").write_text(
        f"Source file: {audio}\nCaller ID: 4165550101\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "find_ffprobe", lambda: str(tmp_path / "missing-ffprobe"))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    record = parse_transcript(tmp_path / "message.txt")
    assert client.get(f"/transcript/{record.record_id}/duration").status_code == 502
    assert "Could not read voicemail recording duration" in caplog.text


def test_duration_batch_caches_local_audio_and_isolates_missing_recordings(tmp_path, monkeypatch):
    audio = tmp_path / "voicemail.wav"
    audio.write_bytes(b"recording")
    transcript = tmp_path / "message.txt"
    transcript.write_text(f"Source file: {audio}\n\nTranscript:\nMessage.", encoding="utf-8")
    record_id = parse_transcript(transcript).record_id
    missing_id = "0" * 16
    probes = []

    def probe(path):
        probes.append(path)
        return "00:00:02"

    monkeypatch.setattr(webapp, "_recording_duration", probe)
    app = create_app(str(tmp_path), "admin", "secret")
    assert app.test_client().get("/api/transcript-durations").status_code == 401
    client = _logged_in(app)
    query = [("record_id", record_id), ("record_id", missing_id)]
    assert client.get("/api/transcript-durations", query_string=query).json == {
        record_id: "00:00:02", missing_id: None,
    }
    assert client.get(f"/transcript/{record_id}/duration").json == {"duration": "00:00:02"}
    assert len(probes) == 1
    audio.write_bytes(b"a different recording")
    assert client.get("/api/transcript-durations", query_string=query).json[record_id] == "00:00:02"
    assert len(probes) == 2
    assert client.get("/api/transcript-durations?record_id=invalid").status_code == 400
    assert client.get(
        "/api/transcript-durations", query_string=[("record_id", record_id)] * 26,
    ).status_code == 400


@pytest.mark.parametrize("sort_order", ["newest", "oldest"])
def test_transcript_returns_to_originating_call_history(tmp_path, sort_order):
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100"})
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    phone = "+1 (416) 555-0101"
    page = client.get("/calls", query_string={"phone": phone, "call_sort": sort_order})
    link = re.search(r'href="([^"]+)">View transcript</a>', page.get_data(as_text=True))
    assert link is not None
    detail = client.get(html.unescape(link.group(1))).get_data(as_text=True)
    back = re.search(r'href="([^"]+)">← Back to call history</a>', detail)
    assert back is not None
    back_url = html.unescape(back.group(1))
    assert urlsplit(back_url).path == "/calls"
    record = parse_transcript(tmp_path / "message.txt")
    assert urlsplit(back_url).fragment == f"message-{record.record_id}"
    assert parse_qs(urlsplit(back_url).query) == {"phone": [phone], "call_sort": [sort_order]}
    returned = client.get(back_url).get_data(as_text=True)
    assert f'name="phone" value="{phone}"' in returned
    assert f'<option value="{sort_order}" selected>' in returned
    assert "View transcript" in returned

    other_sort = "oldest" if sort_order == "newest" else "newest"
    form = re.search(r'<form method="get" action="([^"]+)">(.*?)</form>', detail, re.S)
    assert form is not None
    hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form.group(2)))
    hidden = {key: html.unescape(value) for key, value in hidden.items()}
    changed = client.get(html.unescape(form.group(1)), query_string={
        **hidden, "call_sort": other_sort,
    }).get_data(as_text=True)
    assert f'href="{html.escape(back_url, quote=True)}">← Back to call history</a>' in changed

    direct = client.get(
        f"/transcript/{record.record_id}?date=2026-12-21&sort=oldest"
    ).get_data(as_text=True)
    assert 'href="/?date=2026-12-21&amp;sort=oldest">← Back to transcripts</a>' in direct


@pytest.mark.parametrize("entry", ["header", "message"])
def test_call_history_returns_to_originating_calendar_after_transcript(tmp_path, entry):
    (tmp_path / "message.txt").write_text(
        "Voicemail date: November 05, 2026\nCaller ID: 4165550101\n\n"
        "Transcript:\nMessage.",
        encoding="utf-8",
    )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100"})
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    def link(page, pattern):
        match = re.search(pattern, page)
        assert match is not None
        return html.unescape(match.group(1))

    page = client.get(
        "/?date=2026-11-05&month=2026-11&sort=oldest&q=message"
    ).get_data(as_text=True)
    if entry == "header":
        history_url = link(page, r'href="([^"]+)">Call history</a>')
    else:
        history_url = link(page, r'href="([^"]+)"\s+aria-label="View call history for Caller ID"')
    history = client.get(history_url).get_data(as_text=True)
    search_form = re.search(r'<form method="get" action="([^"]+)">(.*?)</form>', history, re.S)
    assert search_form is not None
    fields = dict(re.findall(
        r'<input type="hidden" name="([^"]+)" value="([^"]*)">', search_form.group(2)
    ))
    fields = {key: html.unescape(value) for key, value in fields.items()}
    fields["phone"] = "4165550101"
    history = client.get(html.unescape(search_form.group(1)), query_string=fields).get_data(as_text=True)
    sort_form = re.search(
        r'<form method="get" action="([^"]+)">\s*<input type="hidden" name="phone"(.*?)</form>',
        history, re.S,
    )
    assert sort_form is not None
    fields.update(dict(re.findall(
        r'<input type="hidden" name="([^"]+)" value="([^"]*)">', sort_form.group(2)
    )))
    fields["call_sort"] = "oldest"
    history = client.get(html.unescape(sort_form.group(1)), query_string=fields).get_data(as_text=True)
    detail_url = link(history, r'href="([^"]+)">View transcript</a>')
    detail = client.get(detail_url).get_data(as_text=True)
    detail_form = re.search(r'<form method="get" action="([^"]+)">(.*?)</form>', detail, re.S)
    assert detail_form is not None
    detail_fields = dict(re.findall(
        r'<input type="hidden" name="([^"]+)" value="([^"]*)">', detail_form.group(2)
    ))
    detail_fields = {key: html.unescape(value) for key, value in detail_fields.items()}
    detail_fields["call_sort"] = "newest"
    detail = client.get(
        html.unescape(detail_form.group(1)), query_string=detail_fields
    ).get_data(as_text=True)
    history_url = link(detail, r'href="([^"]+)">← Back to call history</a>')
    history = client.get(history_url).get_data(as_text=True)
    assert '<option value="oldest" selected>' in history
    calendar_url = link(history, r'href="([^"]+)">← Back to transcripts</a>')
    returned = client.get(calendar_url).get_data(as_text=True)
    assert "Messages for 2026-11-05" in returned
    assert "Message." in returned
    assert parse_qs(urlsplit(calendar_url).query)["sort"] == ["oldest"]
    assert parse_qs(urlsplit(calendar_url).query)["q"] == ["message"]
    record = parse_transcript(tmp_path / "message.txt")
    assert urlsplit(calendar_url).fragment == (
        f"message-{record.record_id}" if entry == "message" else ""
    )


def test_call_history_preserves_caller_and_phone_filters_through_updates(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get(
        "/?date=2026-11-05&caller=4165550101&phone=4165550101&sort=oldest"
    ).get_data(as_text=True)
    match = re.search(r'href="([^"]+)">Call history</a>', page)
    assert match is not None
    history_url = html.unescape(match.group(1))
    for endpoint, data in (
        ("business-lines", {
            "csrf_token": webapp._action_token(app, "global", "business-lines"),
            "Autoattendant": "9055550100",
        }),
        ("import", {
            "csrf_token": webapp._action_token(app, "global", "import-calls"),
            "csv": (io.BytesIO(_call_csv({})), "calls.csv"),
        }),
    ):
        query = urlsplit(history_url).query
        response = client.post(f"/calls/{endpoint}?{query}", data=data)
        assert response.status_code == 302
        history_url = response.location

    history = client.get(history_url + "&phone=6475550102").get_data(as_text=True)
    match = re.search(r'href="([^"]+)">← Back to transcripts</a>', history)
    assert match is not None
    calendar_url = html.unescape(match.group(1))
    args = parse_qs(urlsplit(calendar_url).query)
    assert args["date"] == ["2026-11-05"]
    assert args["caller"] == ["4165550101"]
    assert args["phone"] == ["4165550101"]
    assert args["sort"] == ["oldest"]
    assert b"Messages linked to 4165550101" in client.get(calendar_url).data


def test_call_history_rejects_business_number_as_voicemail_caller(tmp_path):
    (tmp_path / "message.txt").write_text(
        "Caller ID: 9055550100\nExtracted phone: 9055550101\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    token = webapp._action_token(app, "global", "business-lines")
    client.post("/calls/business-lines", data={
        "csrf_token": token, "Autoattendant": "9055550100", "Fax": "9055550101",
    })
    record = parse_transcript(tmp_path / "message.txt")
    assert b"No usable external caller number" in client.get(
        f"/transcript/{record.record_id}"
    ).data


def test_message_call_history_button_uses_only_valid_external_caller_id(tmp_path):
    metadata = {
        "caller.txt": "Caller ID: +1 (416) 555-0101\nExtracted phone: 6475550101\n",
        "no-caller.txt": "Extracted phone: 6475550102\n",
        "business.txt": "Caller ID: 9055550100\nExtracted phone: 6475550103\n",
    }
    for filename, fields in metadata.items():
        (tmp_path / filename).write_text(
            fields + "Voicemail date: December 21, 2026\n\nTranscript:\nMessage.",
            encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)

    def message_row(filename, page):
        record = parse_transcript(tmp_path / filename)
        section = page.split(f'data-record-id="{record.record_id}"', 1)[1]
        return section.split("</section>", 1)[0]

    page = client.get("/?date=2026-12-21").get_data(as_text=True)
    assert "Configure business lines to use call history." in message_row("caller.txt", page)
    client.post("/calls/business-lines", data={
        "csrf_token": webapp._action_token(app, "global", "business-lines"),
        "Autoattendant": "9055550100",
    })
    page = client.get("/?date=2026-12-21").get_data(as_text=True)
    caller = message_row("caller.txt", page)
    actions = re.search(r'<div class="metadata-actions">(.*?)</div>', caller, re.S)
    assert actions is not None
    actions = actions.group(1)
    assert actions.index('aria-label="View transcript details"') < actions.index(
        'aria-label="View call history for Caller ID"'
    )
    assert 'href="/calls?phone=4165550101&amp;' in actions
    assert "6475550101" not in actions
    assert b'name="phone" value="4165550101"' in client.get("/calls?phone=4165550101").data

    no_caller = message_row("no-caller.txt", page)
    assert 'aria-label="Call history unavailable: Caller ID is unavailable."' in no_caller
    assert 'href="/calls?phone=6475550102&amp;' in no_caller
    business = message_row("business.txt", page)
    assert 'aria-label="Call history unavailable: Caller ID is a configured business line."' in business
    assert 'href="/calls?phone=9055550100"' not in business


def test_call_history_combines_autoattendant_transfer_legs(tmp_path):
    transcript = tmp_path / "message.txt"
    transcript.write_text("Caller ID: 4165550101\n\nTranscript:\nMessage.", encoding="utf-8")
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Start time": "2026-Dec-21 09:00:00 EST",
         "End time": "2026-Dec-21 09:01:25 EST", "Call duration": "00:01:25"},
        {"Caller": "+1 (416) 555-0101", "Start time": "2026-Dec-21 09:00:39 EST",
         "End time": "2026-Dec-21 09:01:25 EST", "Call duration": "00:00:46"},
        {"Caller": "9055550100", "Receiving number": "9055550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:00:39 EST",
         "End time": "2026-Dec-21 09:01:25 EST", "Call duration": "00:00:46"},
    ))
    calls = store.search("4165550101")
    assert len(calls) == 1
    assert calls[0]["Caller"] == "4165550101"
    assert calls[0]["Receiving number"] == "9055550101"
    assert calls[0]["Start time"] == "2026-Dec-21 09:00:00 EST"
    assert calls[0]["Call duration"] == "00:01:25"
    assert store.search("9055550101") == calls
    auto_calls = store.search("9055550100")
    assert len(auto_calls) == 1
    assert auto_calls[0]["Caller"] == "9055550100"
    assert store.summary()[0] == 3

    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    record = parse_transcript(transcript)
    for page in (
        client.get("/calls?phone=4165550101").get_data(as_text=True),
        client.get(f"/transcript/{record.record_id}").get_data(as_text=True),
    ):
        table = re.search(r'<table class="call-table".*?</table>', page, re.S)
        assert table is not None
        assert table.group().count("<td>Call</td>") == 1
        assert "4165550101" in table.group()
        assert "9055550101" in table.group()
        assert "00:01:25" in table.group()
        assert "Possible transfer via autoattendant" not in table.group()


def test_call_history_does_not_infer_ambiguous_or_mismatched_transfers(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    incoming = {"Caller": "4165550101"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    store.import_csv(_call_csv(
        {**incoming, "End time": "2026-Dec-21 09:01:00 EST"},
        {**incoming, "Caller": "4165550102", "End time": "2026-Dec-21 09:01:00 EST"},
        {**transfer, "End time": "2026-Dec-21 09:01:00 EST"},
        {**incoming, "Start time": "2026-Dec-21 10:00:00 EST",
         "End time": "2026-Dec-21 10:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 10:00:30 EST",
         "End time": "2026-Dec-21 10:01:01 EST"},
        {**incoming, "Start time": "2026-Dec-21 11:00:30 EST",
         "End time": "2026-Dec-21 11:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 11:00:00 EST",
         "End time": "2026-Dec-21 11:01:00 EST"},
        {**incoming, "Start time": "2026-Dec-21 12:00:00 EST",
         "End time": "2026-Dec-21 12:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 12:00:30 EST",
         "End time": "2026-Dec-21 12:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-21 12:00:45 EST",
         "End time": "2026-Dec-21 12:01:00 EST"},
    ))
    assert len(store.search("4165550101")) == 4
    assert all(call["Receiving number"] == "9055550100"
               for call in store.search("4165550101"))
    assert len(store.search("9055550101")) == 5


def test_call_history_transfer_deduplicates_reception_leg_and_respects_activation(tmp_path):
    store = CallHistory(str(tmp_path))
    store.save_business_lines(
        {"Autoattendant": "9055550100", "Receptionist": "9055550101"},
        {"number": "9055550100", "activation_date": "2026-12-21"},
    )
    incoming = {"Caller": "4165550101"}
    transfer = {"Caller": "9055550100", "Receiving number": "9055550101",
                "Calling/Receiving": "Calling"}
    reception = {"Caller": "4165550101", "Receiving number": "9055550101"}
    store.import_csv(_call_csv(
        incoming, {**transfer, "Start time": "2026-Dec-21 09:00:30 EST"},
        {**reception, "Start time": "2026-Dec-21 09:00:30 EST"},
        {**incoming, "Start time": "2026-Dec-20 09:00:00 EST",
         "End time": "2026-Dec-20 09:01:00 EST"},
        {**transfer, "Start time": "2026-Dec-20 09:00:30 EST",
         "End time": "2026-Dec-20 09:01:00 EST"},
    ))
    calls = store.search("4165550101")
    assert len(calls) == 2
    assert calls[0]["Start time"] == "2026-Dec-20 09:00:00 EST"
    assert calls[0]["Receiving number"] == "9055550100"
    assert calls[1]["Start time"] == "2026-Dec-21 09:00:00 EST"
    assert calls[1]["Receiving number"] == "9055550101"
    reception_calls = store.search("9055550101")
    assert len(reception_calls) == 2
    assert reception_calls[0]["Caller"] == "9055550100"
    assert reception_calls[1] == calls[1]


def test_call_history_shows_autoattendant_calls_without_reception_transfer(tmp_path):
    transcript = tmp_path / "message.txt"
    transcript.write_text(
        "Caller ID: 4165550101\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Receiving number": "+1 (905) 555-0100",
         "Start time": "2026-Dec-21 09:00:00 EST", "Call transfer": "Used"},
        {"Caller": "4165550101", "Receiving number": "9055550100",
         "Start time": "2026-Dec-21 10:00:00 EST"},
        {"Caller": "4165550101", "Receiving number": "9055550101",
         "Start time": "2026-Dec-21 11:00:00 EST"},
        {"Caller": "9055550100", "Receiving number": "4165550101",
         "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 12:00:00 EST"},
        {"Caller": "4165550101", "Receiving number": "Private",
         "Start time": "2026-Dec-21 13:00:00 EST"},
    ))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    assert len(store.search("4165550101")) == 5
    store.save_business_lines({"Autoattendant": "9055550100"})
    assert len(store.search("4165550101")) == 5
    response = client.post("/calls/business-lines", data={
        "csrf_token": webapp._action_token(app, "global", "business-lines"),
        "Autoattendant": "9055550100", "Receptionist": "9055550101",
    })
    assert response.status_code == 302
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Receiving number": "9055550100",
         "Start time": "2026-Dec-21 14:00:00 EST", "Redirected Call": "Yes"},
    ))
    page = client.get("/calls?phone=4165550101").get_data(as_text=True)
    record = parse_transcript(transcript)
    detail = client.get(f"/transcript/{record.record_id}").get_data(as_text=True)
    page_table = re.search(r'<table class="call-table" aria-label="Call history">(.*?)</table>', page, re.S)
    detail_table = re.search(r'<table class="call-table" aria-label="Related calls">(.*?)</table>', detail, re.S)
    assert page_table is not None and detail_table is not None
    for output in (page_table.group(1), detail_table.group(1)):
        assert "09:00:00 EST" in output
        assert "10:00:00 EST" in output
        assert "14:00:00 EST" in output
        assert "11:00:00 EST" in output
        assert "12:00:00 EST" in output
        assert "13:00:00 EST" in output
    assert "6 imported calls" in page
    assert len(store.search("9055550100")) == 4
    assert store.summary()[0] == 6
    store.save_business_lines({"Autoattendant": "9055550109"})
    assert len(store.search("4165550101")) == 6


def test_call_history_upload_accepts_report_larger_than_other_forms(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    contents = _call_csv(*({} for _ in range(250)))
    assert len(contents) > 16 * 1024
    response = client.post("/calls/import", data={
        "csrf_token": webapp._action_token(app, "global", "import-calls"),
        "csv": (io.BytesIO(contents), "calls.csv"),
    }, follow_redirects=True)
    assert response.status_code == 200
    assert b"Imported 250 new call records" in response.data


@pytest.mark.parametrize("sort_order", ["newest", "oldest"])
def test_call_history_tables_sort_with_undated_voicemails_last(tmp_path, sort_order):
    (tmp_path / "dated.txt").write_text(
        "Caller ID: 4165550101\n"
        "Voicemail date: December 21, 2026\nVoicemail time: 09:30 AM\n\n"
        "Transcript:\nDated voicemail.",
        encoding="utf-8",
    )
    (tmp_path / "undated.txt").write_text(
        "Caller ID: 4165550101\n\nTranscript:\nUndated voicemail.",
        encoding="utf-8",
    )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550109"})
    store.import_csv(_call_csv(
        {"Caller": "4165550101", "Start time": "2026-Dec-21 11:00:00 EST",
         "Call transfer": "Used"},
        {"Caller": "4165550101", "Start time": "2026-Dec-21 09:00:00 EST"},
    ))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    sort_arg = "" if sort_order == "newest" else "&call_sort=oldest"
    page = client.get(f"/calls?phone=4165550101{sort_arg}").get_data(as_text=True)
    assert 'role="region" aria-label="Call history results" tabindex="0"' in page
    assert f'<option value="{sort_order}" selected>' in page
    table = re.search(r'<table class="call-table" aria-label="Call history">(.*?)</table>', page, re.S)
    assert table is not None
    table = table.group(1)
    times = ["09:00:00 EST", "09:30 AM", "11:00:00 EST"]
    if sort_order == "newest":
        times.reverse()
    assert [table.index(value) for value in times] == sorted(table.index(value) for value in times)
    assert table.index(times[-1]) < table.index("Date unavailable")
    assert "Transfer: Used" in table
    assert table.count("View transcript") == 2
    assert f"call_sort={sort_order}" in table
    record = parse_transcript(tmp_path / "dated.txt")
    detail = client.get(
        f"/transcript/{record.record_id}?date=2026-12-21&sort=oldest{sort_arg}"
    ).get_data(as_text=True)
    assert 'aria-label="Related calls for Caller ID 4165550101"' in detail
    assert f'<option value="{sort_order}" selected>' in detail
    assert '<input type="hidden" name="date" value="2026-12-21">' in detail
    assert '<input type="hidden" name="sort" value="oldest">' in detail
    assert f"call_sort={sort_order}" in detail
    table = re.search(r'<table class="call-table" aria-label="Related calls">(.*?)</table>', detail, re.S)
    assert table is not None
    table = table.group(1)
    assert (table.index("09:00:00 EST") < table.index("11:00:00 EST")) == (sort_order == "oldest")
    assert "Transfer: Used" in table
    assert client.get("/calls?phone=4165550101&call_sort=invalid").status_code == 400
    assert client.get(f"/transcript/{record.record_id}?call_sort=invalid").status_code == 400


def test_configured_title_on_login_and_transcripts(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret", title="Family & Friends")
    client = app.test_client()
    login = client.get("/login")
    assert b"<title>Family &amp; Friends</title>" in login.data
    assert b"<h1>Family &amp; Friends</h1>" in login.data
    with client.session_transaction() as state:
        csrf = state["login_csrf"]
    failed = client.post("/login", data={
        "username": "admin", "password": "wrong", "csrf_token": csrf,
    })
    assert b"<h1>Family &amp; Friends</h1>" in failed.data
    assert client.post("/login", data={
        "username": "admin", "password": "secret", "csrf_token": csrf,
    }).status_code == 302
    main = client.get("/")
    assert b"<title>Family &amp; Friends</title>" in main.data
    assert b"<h1>Family &amp; Friends</h1>" in main.data


def test_default_title_and_invalid_title(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    assert b"<h1>Buzz</h1>" in app.test_client().get("/login").data
    assert b"<h1>Buzz transcripts</h1>" in _logged_in(app).get("/").data
    with pytest.raises(webapp.WebAppError, match="non-empty"):
        create_app(str(tmp_path), "admin", "secret", title="  ")


def test_web_title_command_line(tmp_path, monkeypatch):
    apps = []
    monkeypatch.setenv("BUZZ_WEB_USERNAME", "admin")
    monkeypatch.setenv("BUZZ_WEB_PASSWORD", "secret")
    monkeypatch.setattr(webapp, "serve", lambda app, **kwargs: apps.append(app))
    assert webapp.run_web_app(["--directory", str(tmp_path), "--title", "Voicemail"]) == 0
    assert b"<h1>Voicemail</h1>" in apps[0].test_client().get("/login").data
    assert b"<h1>Voicemail</h1>" in _logged_in(apps[0]).get("/").data


def test_login_logout_and_session_security(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()
    assert client.get("/api/transcripts").status_code == 401
    assert client.get(
        "/api/transcripts", headers={"Authorization": "Basic YWRtaW46c2VjcmV0"}
    ).status_code == 401
    assert client.post("/login", data={"username": "admin", "password": "secret"}).status_code == 400
    login_page = client.get("/login")
    cookie = login_page.headers["Set-Cookie"]
    assert cookie.startswith("buzz_session=")
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie
    with client.session_transaction() as state:
        csrf = state["login_csrf"]
    assert client.post("/login", data={
        "username": "admin", "password": "secret", "csrf_token": csrf,
    }).status_code == 302
    assert client.get("/api/transcripts").status_code == 200
    saved_cookie = client.get_cookie("buzz_session")
    assert saved_cookie is not None
    assert client.post("/logout").status_code == 400
    token = webapp._action_token(app, "global", "logout")
    assert client.post("/logout", data={"csrf_token": token}).status_code == 302
    assert client.get("/api/transcripts").status_code == 401
    client.set_cookie("buzz_session", saved_cookie.value)
    assert client.get("/api/transcripts").status_code == 401


def test_login_csrf_token_survives_multiple_login_page_loads(tmp_path):
    client = create_app(str(tmp_path), "admin", "secret").test_client()
    client.get("/login")
    with client.session_transaction() as state:
        csrf = state["login_csrf"]

    client.get("/login")
    with client.session_transaction() as state:
        assert state["login_csrf"] == csrf

    response = client.post(
        "/login", data={"username": "admin", "password": "secret", "csrf_token": csrf}
    )
    assert response.status_code == 302


def test_login_attempts_are_throttled_and_recover(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(webapp.time, "monotonic", lambda: clock[0])
    client = create_app(str(tmp_path), "admin", "secret").test_client()
    client.get("/login")
    with client.session_transaction() as state:
        csrf = state["login_csrf"]
    data = {"username": "admin", "password": "wrong", "csrf_token": csrf}
    for _ in range(5):
        assert client.post("/login", data=data).status_code == 401
    data["password"] = "secret"
    assert client.post("/login", data=data).status_code == 429
    other = client.application.test_client()
    other.get("/login")
    with other.session_transaction() as state:
        other_csrf = state["login_csrf"]
    assert other.post("/login", data={
        "username": "admin", "password": "secret", "csrf_token": other_csrf,
    }).status_code == 429
    clock[0] += 301
    assert client.post("/login", data=data).status_code == 302


def test_health_token_does_not_grant_transcript_access(tmp_path):
    client = create_app(str(tmp_path), "admin", "secret", health_token="test-token").test_client()
    headers = {"X-Buzz-Health-Token": "test-token"}
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers=headers).status_code == 200
    assert client.get("/health/live").status_code == 401
    assert client.get("/health/live", headers=headers).get_json() == {"status": "ok"}
    assert client.get("/api/transcripts", headers=headers).status_code == 401


def test_lightweight_health_does_not_access_transcript_index(tmp_path, monkeypatch):
    client = create_app(str(tmp_path), "admin", "secret", health_token="test-token").test_client()

    def fail(*args):
        raise AssertionError("liveness must not scan transcripts")

    monkeypatch.setattr(webapp.TranscriptIndex, "count", fail)
    assert client.get("/health/live", headers={"X-Buzz-Health-Token": "test-token"}).json == {
        "status": "ok",
    }


def test_session_expires(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(webapp.time, "monotonic", lambda: clock[0])
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert client.get("/api/transcripts").status_code == 200
    clock[0] += 8 * 60 * 60
    assert client.get("/api/transcripts").status_code == 401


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


def test_parse_transcript_metadata_table(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "| Voicemail date | Voicemail time | Extracted phone | Received date | "
        "Gmail message ID |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| November 03, 2026 | 01:53 PM | 416-832-0610 | "
        "2026-11-05 14:00:00-05:00 | 1a2805b6b873c9f0 |\n"
        "\nTranscript:\nMessage.",
        encoding="utf-8",
    )

    record = parse_transcript(transcript_path)
    assert record.voicemail_date == "November 03, 2026"
    assert record.voicemail_time == "01:53 PM"
    assert record.extracted_phone == "416-832-0610"
    assert record.received_date == "2026-11-05 14:00:00-05:00"
    assert record.gmail_message_id == "1a2805b6b873c9f0"
    assert record.transcript == "Message."


def test_received_and_voicemail_dates_in_web_and_index(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Email date: 2026-11-04 12:00:00-05:00\n"
        "Received date: 2026-11-05 14:00:00-05:00\n"
        "Transcribed date: 2026-11-06 09:00:00-05:00\n"
        "Voicemail date: November 03, 2026\n"
        "Voicemail time: 01:53 PM\n"
        "Extracted phone: 416-832-0610\n"
        "Gmail message ID: 1a2805b6b873c9f0\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    index = webapp.TranscriptIndex(str(tmp_path))
    assert index.search("", "2026-11-05", "")[0].record_id == record.record_id
    assert index.search("", "2026-11-04", "") == []
    records, counts, _ = index.calendar("", "", datetime.date(2026, 11, 3))
    assert records[0].record_id == record.record_id
    assert counts == {datetime.date(2026, 11, 3): 1}
    assert index.calendar("", "", datetime.date(2026, 11, 5))[0] == []
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    for path in ("/?date=2026-11-03", f"/transcript/{record.record_id}"):
        response = client.get(path)
        metadata_row = response.data.split(b'<div class="metadata-table">', 1)[1]
        assert metadata_row.split(b"</tr>", 1)[0].count(b"<td>") == (
            8 if path.startswith("/?") else 6
        )
        assert b"Transcribed date" in response.data
        assert b"Received date" not in response.data
        assert b"2026-11-06 09:00:00-05:00" in response.data
        assert b"Voicemail date" in response.data
        assert b"November 03, 2026" in response.data
        assert b"Voicemail time" in response.data
        assert b"01:53 PM" in response.data
        assert b"Email date" not in response.data
        metadata_values = [
            b"November 03, 2026",
            b"01:53 PM",
            b"416-832-0610",
            b"2026-11-06 09:00:00-05:00",
            b"1a2805b6b873c9f0",
        ]
        assert [response.data.index(value) for value in metadata_values] == sorted(
            response.data.index(value) for value in metadata_values
        )
    data = client.get("/api/transcripts").get_json()[0]
    assert data["email_date"] == "2026-11-04 12:00:00-05:00"
    assert data["received_date"] == "2026-11-05 14:00:00-05:00"
    assert data["voicemail_date"] == "November 03, 2026"
    assert data["voicemail_time"] == "01:53 PM"


def test_web_metadata_table_shows_phone_not_detected(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Voicemail date: December 16, 2026\n"
        "Voicemail time: 02:36 PM\n"
        "Received date: 2026-12-16 14:36:00-05:00\n"
        "Transcribed date: 2026-12-16 14:37:00-05:00\n"
        "Gmail message ID: 1a2805b68f73c9f0\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    for path in ("/?date=2026-12-16", f"/transcript/{record.record_id}"):
        response = client.get(path)
        metadata_row = response.data.split(b'<div class="metadata-table">', 1)[1]
        assert metadata_row.split(b"</tr>", 1)[0].count(b"<td>") == (
            8 if path.startswith("/?") else 6
        )
        assert b"Not detected" in response.data
        assert b"December 16, 2026" in response.data
        assert b"02:36 PM" in response.data
        assert b"2026-12-16 14:37:00-05:00" in response.data
        assert b"2026-12-16 14:36:00-05:00" not in response.data
        assert b"1a2805b68f73c9f0" in response.data


def test_voicemail_names_are_extracted_and_shown_in_name_column(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Voicemail date: December 16, 2026\n\nTranscript:\n"
        "Hi, it's Alex Morgan calling about the patient. "
        "The patient's name is Jamie Lee.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    assert record.caller_name == "Alex Morgan"
    assert record.patient_name == "Jamie Lee"
    assert record.related_name == ""

    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    response = client.get("/?date=2026-12-16")
    row = response.data.split(b'<div class="metadata-table">', 1)[1]
    cells = [cell.split(b"</td>", 1)[0] for cell in row.split(b"<td>")[1:]]
    assert len(cells) == 8
    assert b"<strong>Name</strong>" in cells[1]
    assert b"Caller: Alex Morgan" in cells[1]
    assert b"Patient: Jamie Lee" in cells[1]
    assert b"Voicemail date" in cells[2]


def test_voicemail_name_extraction_ignores_unlabeled_people(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    text = (
        "I am calling about Alex Morgan and Jamie Lee. "
        "The patient is stable. This is the clinic."
    )
    transcript_path.write_text(
        f"\n\nTranscript:\n{text}",
        encoding="utf-8",
    )
    assert extract_voicemail_names(text) == ("", "", "")
    record = parse_transcript(transcript_path)
    assert record.caller_name == ""
    assert record.patient_name == ""
    assert record.related_name == ""


@pytest.mark.parametrize(
    ("text", "expected_name"),
    [
        ("The message is from Sherry Hubert, calling.", "Sherry Hubert"),
        ("Oh hi, Wayne Randall calling.", "Wayne Randall"),
        ("Sherry Hebert, 416-575-7573.", "Sherry Hebert"),
        ("Laporte Michael 905 853 6527 you called for me.", "Laporte Michael"),
        ("Good morning, Ms. Tammy McIntosh calling.", "Tammy McIntosh"),
    ],
)
def test_voicemail_caller_name_extraction_supports_introduction_phrases(
    text, expected_name
):
    assert extract_voicemail_names(text) == (expected_name, "", "")


@pytest.mark.parametrize(
    ("text", "expected_name"),
    [
        (
            "My daughter's prescription needs a copy. Her name is Alyssa Lorenza.",
            "Alyssa Lorenza",
        ),
        ("My daughter's name is Alyssa Lorenza.", "Alyssa Lorenza"),
        ("My friend needs a copy. Her name is Morgan Lee.", "Morgan Lee"),
    ],
)
def test_voicemail_related_name_is_extracted_from_relationship_reference(
    text, expected_name
):
    assert extract_voicemail_names(text) == ("", "", expected_name)


def test_voicemail_related_name_is_shown_with_generic_label(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Voicemail date: December 16, 2026\n\nTranscript:\n"
        "My daughter's prescription needs a copy. Her name is Alyssa Lorenza.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    response = client.get("/?date=2026-12-16")
    row = response.data.split(b'<div class="metadata-table">', 1)[1]
    cell = row.split(b"<td>")[2].split(b"</td>", 1)[0]
    assert record.related_name == "Alyssa Lorenza"
    assert b"Related: Alyssa Lorenza" in cell
    assert b"Patient:" not in cell


def test_transcripts_sort_by_voicemail_date_and_time(tmp_path):
    fixtures = {
        "morning.txt": (
            "Received date: 2026-11-06 15:00:00-05:00\n"
            "Voicemail date: November 05, 2026\nVoicemail time: 09:00 AM"
        ),
        "afternoon.txt": (
            "Received date: 2026-11-06 10:00:00-05:00\n"
            "Voicemail date: November 05, 2026\nVoicemail time: 01:53 PM"
        ),
        "fallback.txt": "Received date: 2026-11-05 12:00:00-05:00",
        "next-day.txt": (
            "Received date: 2026-11-05 08:00:00-05:00\n"
            "Voicemail date: November 06, 2026\nVoicemail time: 12:01 AM"
        ),
    }
    for name, metadata in fixtures.items():
        (tmp_path / name).write_text(
            f"{metadata}\n\nTranscript:\n{name}", encoding="utf-8"
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    page = client.get("/?date=2026-11-05").data
    assert page.index(b"afternoon.txt") < page.index(b"fallback.txt") < page.index(b"morning.txt")
    page = client.get("/?date=2026-11-05&sort=oldest").data
    assert page.index(b"morning.txt") < page.index(b"fallback.txt") < page.index(b"afternoon.txt")
    records = client.get("/api/transcripts").get_json()
    assert [record["filename"] for record in records] == [
        "next-day.txt", "afternoon.txt", "fallback.txt", "morning.txt",
    ]


@pytest.mark.parametrize("sort", ["newest", "oldest"])
def test_high_priority_messages_are_highlighted_and_sorted_first(tmp_path, sort):
    for name, priority, time in (
        ("normal", "Normal", "03:00 PM"),
        ("urgent", "Urgent", "01:00 PM"),
        ("high", "HIGH", "02:00 PM"),
        ("unknown", "", "04:00 PM"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Priority: {priority}\nVoicemail date: November 05, 2026\n"
            f"Voicemail time: {time}\n\nTranscript:\n{name} message.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get(f"/?date=2026-11-05&sort={sort}").data
    messages = [part.split(b"</section>", 1)[0] for part in page.split(
        b'<section class="transcript'
    )[1:]]
    expected = ["high", "urgent", "unknown", "normal"] if sort == "newest" else [
        "urgent", "high", "normal", "unknown"
    ]
    assert len(messages) == 4
    for message, name in zip(messages, expected):
        assert f"{name} message.".encode() in message
        assert (b"priority-message" in message) == (name in {"high", "urgent"})
    assert b"Priority: Urgent" in messages[expected.index("urgent")]
    assert b"Priority: Normal" in messages[expected.index("normal")]
    urgent_id = parse_transcript(tmp_path / "urgent.txt").record_id
    assert b"<dt>Priority</dt><dd>Urgent</dd>" in client.get(
        f"/transcript/{urgent_id}"
    ).data
    data = client.get(f"/api/transcripts?sort={sort}").get_json()
    assert [item["filename"] for item in data] == [f"{name}.txt" for name in expected]
    assert data[0]["voicemail_priority"] in ("HIGH", "Urgent")


def test_operator_priority_override_updates_views_filters_and_survives_restart(tmp_path):
    path = tmp_path / "message.txt"
    content = "Priority: Normal\nVoicemail date: November 05, 2026\n\nTranscript:\nMessage."
    path.write_text(content, encoding="utf-8")
    (tmp_path / "other.txt").write_text(
        "Priority: Normal\nVoicemail date: November 06, 2026\n\nTranscript:\nOther.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(path).record_id
    url = f"/transcript/{record_id}/priority?date=2026-11-05&priority=high"
    token = webapp._action_token(app, record_id, "priority")
    assert b"Change priority" in client.get("/?date=2026-11-05").data
    assert client.post(url, data={"action": "save", "priority": "Urgent"}).status_code == 400
    for data in (
        {"action": "save"},
        {"action": "save", "priority": "x" * 101},
        {"action": "save", "priority": "High\nLow"},
        {"action": "invalid", "priority": "High"},
    ):
        assert client.post(url, data={**data, "priority_token": token}).status_code == 400
    response = client.post(url, data={
        "action": "save", "priority": " Urgent ", "priority_token": token,
    })
    assert response.location.endswith(
        f"/transcript/{record_id}?date=2026-11-05&priority=high"
    )
    assert path.read_text(encoding="utf-8") == content
    page = client.get("/?date=2026-11-05&priority=high").data
    assert b"priority-message" in page and b"Priority: Urgent" in page
    assert b'value="value:urgent"' in page
    data = client.get("/api/transcripts?priority=value:urgent").get_json()
    assert [row["filename"] for row in data] == ["message.txt"]
    assert client.get("/api/transcripts?priority=missing").get_json() == []
    assert client.get("/api/transcripts?q=urgent").get_json()[0]["filename"] == "message.txt"
    assert client.get("/api/transcripts").get_json()[0]["filename"] == "message.txt"
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert b"<dt>Priority</dt><dd>Urgent</dd>" in restarted.get(
        f"/transcript/{record_id}"
    ).data
    assert client.post(url, data={
        "action": "save", "priority": "", "priority_token": token,
    }).status_code == 302
    assert {row["filename"] for row in client.get(
        "/api/transcripts?priority=value:normal"
    ).get_json()} == {"message.txt", "other.txt"}
    assert client.post(url, data={"action": "reset", "priority_token": token}).status_code == 302
    assert client.get("/api/transcripts?priority=value:normal").get_json()[0][
        "voicemail_priority"
    ] == "Normal"
    assert client.post("/transcript/nonexistent/priority", data={
        "action": "save", "priority": "High",
        "priority_token": webapp._action_token(app, "nonexistent", "priority"),
    }).status_code == 404


def test_priority_override_survives_reprocessing_and_is_removed_with_last_duplicate(tmp_path):
    original = tmp_path / "original.txt"
    metadata = "Gmail message ID: message-1\nSource file: message-1-voice.mp3"
    original.write_text(f"{metadata}\nPriority: Normal\n\nTranscript:\nOriginal.", encoding="utf-8")
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(original).record_id
    assert client.post(f"/transcript/{record_id}/priority", data={
        "action": "save", "priority": "High",
        "priority_token": webapp._action_token(app, record_id, "priority"),
    }).status_code == 302
    original.unlink()
    replacement = tmp_path / "replacement.txt"
    duplicate = tmp_path / "duplicate.txt"
    for path in (replacement, duplicate):
        path.write_text(f"{metadata}\nPriority: Low\n\nTranscript:\nNew.", encoding="utf-8")
    assert {row["voicemail_priority"] for row in client.get(
        "/api/transcripts"
    ).get_json()} == {"High"}
    for index, path in enumerate((replacement, duplicate)):
        current_id = parse_transcript(path).record_id
        assert client.post(f"/transcript/{current_id}/delete", data={
            "confirm": "DELETE", "delete_token": webapp._delete_token(app, current_id),
        }).status_code == 302
        with sqlite3.connect(tmp_path / ".buzz-followup.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM priorities").fetchone()[0] == 1 - index


def test_custom_priority_choices_persist_and_can_be_removed(tmp_path, monkeypatch):
    path = tmp_path / "message.txt"
    path.write_text("Voicemail date: November 05, 2026\n\nTranscript:\nMessage.", encoding="utf-8")
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(path).record_id
    url = f"/transcript/{record_id}/priority?date=2026-11-05"
    token = webapp._action_token(app, record_id, "priority")
    choice_token = webapp._action_token(app, "global", "priority-choices")
    add_url = "/priority-choices/add?date=2026-11-05"
    assert client.post(add_url, data={"choice": "Callback"}).status_code == 400
    for choice in ("  ", "x" * 101, "High\nLow"):
        assert client.post(add_url, data={
            "choice": choice, "priority_choices_token": choice_token,
        }).status_code == 400
    assert client.post(add_url, data={
        "choice": "normal", "priority_choices_token": choice_token,
    }).status_code == 409
    response = client.post(add_url, data={
        "choice": " Callback ", "priority_choices_token": choice_token,
    })
    assert response.location.endswith("/?date=2026-11-05")
    page = client.get("/?date=2026-11-05").data
    assert b'value="value:callback"' in page
    assert b'value="value:Callback"' in page
    assert b"Define a priority" not in page and b"Manage custom priorities" not in page
    monkeypatch.setattr(webapp, "PRIORITY_MANAGEMENT_ENABLED", True)
    enabled_page = client.get("/?date=2026-11-05").data
    assert b"Define a priority" in enabled_page and b"Manage custom priorities" in enabled_page
    monkeypatch.setattr(webapp, "PRIORITY_MANAGEMENT_ENABLED", False)
    assert client.get("/api/transcripts").get_json()[0]["voicemail_priority"] == "Normal"
    assert client.post(add_url, data={
        "choice": "callback", "priority_choices_token": choice_token,
    }).status_code == 409
    assert client.post(url, data={
        "action": "save", "priority_choice": "custom", "priority_token": token,
    }).status_code == 400
    assert client.post(url, data={
        "action": "save", "priority_choice": "value:Normal", "priority_token": token,
    }).status_code == 302
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = restarted.get("/?date=2026-11-05").data
    assert b'value="value:Callback"' in page
    assert client.post(url, data={
        "action": "save", "priority_choice": "value:Callback", "priority_token": token,
    }).status_code == 302
    assert client.post("/priority-choices/remove", data={"choice": "callback"}).status_code == 400
    assert client.post("/priority-choices/remove?date=2026-11-05", data={
        "choice": "callback", "priority_choices_token": choice_token,
    }).location.endswith("/?date=2026-11-05")
    assert client.get("/api/transcripts").get_json()[0]["voicemail_priority"] == "Normal"
    assert b'value="value:Callback"' not in client.get("/?date=2026-11-05").data
    assert client.post(url, data={
        "action": "save", "priority_choice": "value:", "priority_token": token,
    }).status_code == 302
    assert b'value="value:Callback"' not in client.get("/?date=2026-11-05").data
    assert client.post(url, data={
        "action": "save", "priority_choice": "reset", "priority_token": token,
    }).status_code == 302
    assert client.get("/api/transcripts").get_json()[0]["voicemail_priority"] == "Normal"


def test_followup_dialog_on_message_list_preserves_note_and_context(tmp_path):
    path = tmp_path / "message.txt"
    path.write_text("Voicemail date: November 05, 2026\n\nTranscript:\nMessage.", encoding="utf-8")
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(path).record_id
    url = f"/transcript/{record_id}/followup?date=2026-11-05&followup=completed"
    assert client.post(url, data={
        "status": "in_progress", "note": "Call <back>.",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).location.endswith("/?date=2026-11-05&followup=completed")
    page = client.get("/?date=2026-11-05").data
    assert f'data-open-dialog="followup-{record_id}"'.encode() in page
    actions = page.split(b'<div class="followup-actions">', 1)[1].split(b"</div>", 1)[0]
    assert b'name="priority_choice"' in actions and b"Edit follow-up" in actions
    assert b"Save priority" not in actions and b"Define new priority" not in actions
    assert b'id="new-priority"' not in page
    assert f'<dialog class="followup-dialog" id="followup-{record_id}"'.encode() in page
    assert b"Call &lt;back&gt;." in page
    assert b'value="in_progress" selected' in page
    detail = client.get(f"/transcript/{record_id}").data
    assert b"Call &lt;back&gt;." in detail and b"Save follow-up" not in detail


def test_message_list_displays_full_transcript_in_scrollable_region(tmp_path):
    transcript = "Opening " + "word " * 120 + "ending <safely>."
    (tmp_path / "message.txt").write_text(
        f"Voicemail date: November 05, 2026\n\nTranscript:\n{transcript}",
        encoding="utf-8",
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    page = client.get("/?date=2026-11-05").get_data(as_text=True)
    assert 'role="region" aria-label="Message transcript" tabindex="0"' in page
    assert html.escape(transcript) in page


def test_same_day_caller_groups_and_all_dates_view(tmp_path):
    for name, date, time, caller, priority in (
        ("first", "November 05, 2026", "11:00 AM", "416-555-1234", "Urgent"),
        ("second", "November 05, 2026", "09:00 AM", "(416) 555-1234", "Normal"),
        ("other", "November 05, 2026", "10:00 AM", "647-555-1234", "Urgent"),
        ("later", "November 06, 2026", "12:00 PM", "416 555 1234", "Normal"),
        ("later2", "November 06, 2026", "09:00 AM", "416-555-1234", "Normal"),
        ("unknown", "", "", "4165551234", "Normal"),
        ("partial", "November 05, 2026", "08:00 AM", "14165551234", "Normal"),
        ("missing", "November 05, 2026", "07:00 AM", "", "Normal"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\nVoicemail time: {time}\n"
            f"Caller ID: {caller}\nPriority: {priority}\n\nTranscript:\n{name} message.",
            encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/?date=2026-11-05").get_data(as_text=True)
    assert "2 linked messages" in page
    assert page.index("first message.") < page.index("second message.") < page.index("other message.")
    assert "later message." not in page and "unknown message." not in page
    first_id = parse_transcript(tmp_path / "first.txt").record_id
    first_card = page.split(f'data-record-id="{first_id}"', 1)[1].split("</section>", 1)[0]
    caller_url = html.unescape(re.search(r'href="([^"]+)"[^>]*>View caller', first_card).group(1))
    caller_page = client.get(caller_url).get_data(as_text=True)
    assert "Messages linked to 4165551234 (all dates)" in caller_page
    assert all(
        f"{name} message." in caller_page
        for name in ("first", "second", "later", "later2", "unknown")
    )
    assert all(f"{name} message." not in caller_page for name in ("other", "partial", "missing"))
    assert caller_page.index("later message.") < caller_page.index("first message.")

    range_page = client.get(
        "/?date_from=2026-11-05&date_to=2026-11-06"
    ).get_data(as_text=True)
    assert range_page.count('class="caller-group"') == 2
    filtered_page = client.get(
        "/?date=2026-11-05&priority=value:urgent"
    ).get_data(as_text=True)
    card = filtered_page.split(f'data-record-id="{first_id}"', 1)[1].split("</section>", 1)[0]
    filtered_url = html.unescape(re.search(r'href="([^"]+)"[^>]*>View caller', card).group(1))
    assert "priority=" not in filtered_url
    assert "second message." in client.get(filtered_url).get_data(as_text=True)
    narrowed = client.get(
        "/?caller=4165551234&date_from=2026-11-06"
    ).get_data(as_text=True)
    assert "Messages linked to 4165551234 from 2026-11-06" in narrowed
    assert "first message." not in narrowed and "later message." in narrowed

    token = webapp._action_token(app, first_id, "followup")
    response = client.post(
        f"/transcript/{first_id}/followup?caller=4165551234",
        data={"status": "in_progress", "followup_token": token},
        follow_redirects=True,
    )
    assert b"Messages linked to 4165551234 (all dates)" in response.data
    assert b"Follow-up: In progress" in response.data
    assert b"later message." in response.data
    response = client.post(
        f"/transcript/{first_id}/priority?caller=4165551234",
        data={
            "action": "save", "priority_choice": "value:Low", "return_to": "index",
            "priority_token": webapp._action_token(app, first_id, "priority"),
        },
        follow_redirects=True,
    )
    assert b"Messages linked to 4165551234 (all dates)" in response.data
    assert b"Priority: Low" in response.data and b"later message." in response.data
    assert client.get("/?caller=private").status_code == 400


def test_caller_groups_require_valid_number_and_a_known_same_date(tmp_path):
    for name, date, caller in (
        ("a", "November 05, 2026", ""),
        ("b", "November 05, 2026", ""),
        ("c", "November 05, 2026", "Private 1234567"),
        ("d", "November 05, 2026", "Private 1234567"),
        ("e", "", "4165551234"),
        ("f", "", "4165551234"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\nCaller ID: {caller}\n"
            f"\nTranscript:\n{name} message.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    day_page = client.get("/?date=2026-11-05").get_data(as_text=True)
    assert "linked messages" not in day_page
    assert "View caller" not in day_page
    undated = client.get("/?date=undated").get_data(as_text=True)
    assert "linked messages" not in undated
    assert undated.count(">View caller") == 2


def test_caller_groups_match_either_number_and_transitive_connections(tmp_path):
    for name, date, time, caller, phone in (
        ("first", "November 05, 2026", "11:00 AM", "416-555-1234", "647-555-1234"),
        ("second", "November 05, 2026", "10:00 AM", "647 555 1234", "905-555-1234"),
        ("bridge", "November 05, 2026", "09:00 AM", "9055551234", "2895551234"),
        ("phone-only", "November 05, 2026", "08:00 AM", "", "289-555-1234"),
        ("later", "November 06, 2026", "12:00 PM", "2895551234", "6135551234"),
        ("remote", "November 07, 2026", "12:00 PM", "6135551234", ""),
        ("different", "November 05, 2026", "07:00 AM", "16475551234", ""),
        ("invalid", "November 05, 2026", "06:00 AM", "", "Private 2895551234"),
        ("separate-a", "November 05, 2026", "05:00 AM", "2125551234", ""),
        ("separate-b", "November 05, 2026", "04:00 AM", "3475551234", ""),
        ("joiner", "November 05, 2026", "03:00 AM", "2125551234", "3475551234"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\nVoicemail time: {time}\n"
            f"Caller ID: {caller}\nExtracted phone: {phone}\n"
            f"\nTranscript:\n{name} message.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/?date=2026-11-05").get_data(as_text=True)
    group = re.search(r'<div class="caller-group".*?</section>\s*</div>', page, re.S).group(0)
    assert all(f"{name} message." in group for name in ("first", "second", "bridge", "phone-only"))
    assert "different message." not in group and "invalid message." not in group
    groups = re.findall(r'<div class="caller-group".*?</section>\s*</div>', page, re.S)
    assert len(groups) == 2
    assert all(f"{name} message." in groups[1] for name in ("separate-a", "separate-b", "joiner"))
    assert "later message." not in page and "remote message." not in page
    phone_id = parse_transcript(tmp_path / "phone-only.txt").record_id
    card = page.split(f'data-record-id="{phone_id}"', 1)[1].split("</section>", 1)[0]
    caller_url = html.unescape(re.search(r'href="([^"]+)"[^>]*>View caller', card).group(1))
    caller_page = client.get(caller_url).get_data(as_text=True)
    for name in ("first", "second", "bridge", "phone-only", "later", "remote"):
        assert f"{name} message." in caller_page
    assert "different message." not in caller_page and "invalid message." not in caller_page
    assert caller_page.count('class="caller-group"') == 1

    narrowed = client.get(
        "/?caller=4165551234&date_from=2026-11-07&month=2026-11"
    ).get_data(as_text=True)
    assert "remote message." in narrowed and "first message." not in narrowed
    assert 'aria-label="2026-11-07, 1 transcripts"' in narrowed


def test_phone_search_expands_linked_messages_across_dates(tmp_path):
    for name, date, caller, phone, transcript in (
        ("first", "November 05, 2026", "416-555-1234", "647-555-1234", "first message"),
        ("second", "November 06, 2026", "6475551234", "9055551234", "second message"),
        ("third", "November 07, 2026", "9055551234", "", "third message"),
        ("undated", "", "9055551234", "", "undated message"),
        ("text-only", "November 05, 2026", "", "", "call 416-555-1234"),
        ("unrelated", "November 05, 2026", "2125551234", "", "unrelated message"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\nCaller ID: {caller}\nExtracted phone: {phone}\n"
            f"\nTranscript:\n{transcript}.",
            encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)

    page = client.get(
        "/?date=2026-11-05&month=2026-11&phone=4165551234&find_latest=1",
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "Phone search: 4165551234 (all dates)" in page
    for message in ("first message.", "second message.", "third message.", "undated message.",
                    "call 416-555-1234."):
        assert message in page
    assert "unrelated message." not in page
    groups = re.findall(r'<div class="caller-group".*?</section>\s*</div>', page, re.S)
    assert len(groups) == 1
    assert all(f"{name} message." in groups[0] for name in ("first", "second", "third", "undated"))
    assert "call 416-555-1234." not in groups[0]
    assert 'aria-label="2026-11-07, 1 transcripts"' in page

    narrowed = client.get(
        "/?phone=4165551234&date_from=2026-11-06&date_to=2026-11-07"
    ).get_data(as_text=True)
    assert "second message." in narrowed and "third message." in narrowed
    assert "first message." not in narrowed and "undated message." not in narrowed
    filtered = client.get("/?phone=4165551234&q=third").get_data(as_text=True)
    assert "third message." in filtered and "first message." not in filtered

    day_page = client.get(
        "/?date=2026-11-06&month=2026-11&phone=4165551234&phone_day=1"
    ).get_data(as_text=True)
    assert "second message." in day_page and "third message." not in day_page
    day_label = page.index('aria-label="2026-11-06, 1 transcripts"')
    day_link = page[page.rfind("<a href=", 0, day_label):day_label]
    assert "phone_day=1" in day_link
    partial = client.get("/?phone=5551234").get_data(as_text=True)
    assert "unrelated message." in partial
    partial_group = re.search(
        r'<div class="caller-group".*?</section>\s*</div>', partial, re.S
    ).group(0)
    assert "unrelated message." not in partial_group

    record_id = parse_transcript(tmp_path / "first.txt").record_id
    response = client.post(
        f"/transcript/{record_id}/followup?phone=4165551234",
        data={
            "status": "in_progress",
            "followup_token": webapp._action_token(app, record_id, "followup"),
        },
        follow_redirects=True,
    )
    assert b"Phone search: 4165551234 (all dates)" in response.data
    assert b"third message." in response.data and b"Follow-up: In progress" in response.data


def test_priority_filter_and_date_range_compose_and_preserve_navigation(tmp_path):
    for name, date, priority in (
        ("early", "November 01, 2026", "High"),
        ("first", "November 05, 2026", "High"),
        ("normal", "November 06, 2026", "Normal"),
        ("last", "November 07, 2026", "Urgent"),
        ("late", "November 08, 2026", "High"),
        ("undated", "", "High"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Priority: {priority}\nVoicemail date: {date}\n"
            f"Extracted phone: 416-555-1234\n\nTranscript:\n{name} message.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    params = (
        "date=2026-11-06&month=2026-11&priority=high"
        "&date_from=2026-11-05&date_to=2026-11-07&phone=4165551234"
    )
    page = client.get(f"/?{params}").data
    assert b"Messages from 2026-11-05 to 2026-11-07" in page
    assert b"first message." in page and b"last message." in page
    for name in (b"early", b"normal", b"late", b"undated"):
        assert name + b" message." not in page
    assert b"A legacy priority filter is active." in page
    assert b'aria-label="2026-11-05, 1 transcripts"' in page
    assert b'aria-label="2026-11-06, 0 transcripts"' in page
    assert b'name="date_from" value="2026-11-05"' in page
    assert b'name="date_to" value="2026-11-07"' in page
    day_label = page.index(b'aria-label="2026-11-05, 1 transcripts"')
    day_link = page[page.rfind(b"<a href=", 0, day_label):day_label]
    assert b"priority=high" in day_link
    assert b"date_from=" not in day_link and b"date_to=" not in day_link
    record_id = parse_transcript(tmp_path / "first.txt").record_id
    assert b"priority=high" in page and b"date_from=2026-11-05" in page
    detail = client.get(f"/transcript/{record_id}?{params}").data
    assert b"priority=high" in detail and b"date_to=2026-11-07" in detail
    api = client.get(
        "/api/transcripts?priority=high&date_from=2026-11-05"
        "&date_to=2026-11-07&phone=4165551234"
    ).get_json()
    assert {item["filename"] for item in api} == {"first.txt", "last.txt"}

    day_page = client.get("/?date=2026-11-06&priority=high").data
    assert b"Messages for 2026-11-06" in day_page
    assert b"normal message." not in day_page
    assert b"No transcripts match this day and these filters." in day_page
    all_page = client.get("/?date=2026-11-06").data
    assert b"normal message." in all_page


def test_priority_choices_filter_each_value_and_missing_metadata(tmp_path):
    priorities = {
        "high": "High",
        "high-case": "HIGH",
        "urgent": "Urgent",
        "normal": "Normal",
        "low": "Low",
        "unknown": "Unknown",
        "missing": "",
        "custom": "Expedited",
        "unicode": "ÉLEVÉ",
    }
    for name, priority in priorities.items():
        (tmp_path / f"{name}.txt").write_text(
            f"Priority: {priority}\nVoicemail date: November 05, 2026\n\n"
            f"Transcript:\n{name} message.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/?date=2026-11-05").data
    for option in (b"value:high", b"value:urgent", b"value:normal", b"value:low",
                   b"value:unknown", b"value:expedited", b"value:medium"):
        assert b'value="' + option + b'"' in page
    assert page.count(b'value="value:high"') == 1
    for priority, expected in (
        ("value:high", {"high.txt", "high-case.txt"}),
        ("value:urgent", {"urgent.txt"}),
        ("value:normal", {"normal.txt", "missing.txt"}),
        ("value:low", {"low.txt"}),
        ("value:unknown", {"unknown.txt"}),
        ("missing", set()),
        ("value:expedited", {"custom.txt"}),
    ):
        response = client.get(f"/api/transcripts?priority={priority}")
        assert response.status_code == 200
        assert {record["filename"] for record in response.get_json()} == expected
    response = client.get("/api/transcripts", query_string={"priority": "value:élevé"})
    assert {record["filename"] for record in response.get_json()} == {"unicode.txt"}
    assert b"Priority: Normal" in page
    absent = client.get("/?date=2026-11-05&priority=value:absent").data
    assert b'value="value:absent" checked> absent (not currently present)' in absent
    expected_order = ["urgent", "high", "medium", "low", "normal",
                      "absent", "expedited", "unknown", "élevé"]
    for path, field, legend in (
        ("/?date=2026-11-05&priority=value:absent", "priority", "Priority type"),
        ("/reports?report_priority=value:absent", "report_priority", "Priority"),
    ):
        page = client.get(path).get_data(as_text=True)
        panel = re.search(rf"<fieldset><legend>{legend}</legend>(.*?)</fieldset>", page, re.S).group(1)
        assert re.findall(rf'name="{field}" value="value:([^"]+)"', panel) == expected_order


def test_individual_priority_composes_with_filters_and_navigation(tmp_path):
    for name, priority, date in (
        ("match", "Normal", "November 05, 2026"),
        ("other", "Urgent", "November 05, 2026"),
        ("outside", "Normal", "November 06, 2026"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Priority: {priority}\nVoicemail date: {date}\n"
            f"Extracted phone: 416-555-1234\n\nTranscript:\n{name} message.",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    params = (
        "date=2026-11-05&month=2026-11&priority=value:normal"
        "&date_from=2026-11-05&date_to=2026-11-05"
        "&phone=4165551234&followup=completed"
    )
    page = client.get(f"/?{params}").data
    assert b"match message." in page
    assert b"other message." not in page and b"outside message." not in page
    assert b'name="priority" value="value:normal" checked' in page
    assert b'value="value:urgent"' in page
    assert b'aria-label="2026-11-05, 1 transcripts"' in page
    assert b"priority=value:normal" in page
    assert b'name="priority" value="value:normal"' in page
    detail_id = parse_transcript(tmp_path / "match.txt").record_id
    detail = client.get(f"/transcript/{detail_id}?{params}").data
    assert b"priority=value:normal" in detail
    assert {
        row["filename"] for row in client.get(
            "/api/transcripts?priority=value:normal&followup=completed"
            "&date_from=2026-11-05&date_to=2026-11-05&phone=4165551234"
        ).get_json()
    } == {"match.txt"}


def test_combined_filters_and_clear_preserve_search_and_dates(tmp_path):
    for name, priority in (("urgent", "Urgent"), ("normal", "Normal"), ("other", "Urgent")):
        (tmp_path / f"{name}.txt").write_text(
            f"Priority: {priority}\nVoicemail date: November 05, 2026\n"
            f"Extracted phone: 416-555-1234\nGmail message ID: msg-{name}\n"
            f"\nTranscript:\nShared {name}.",
            encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(tmp_path / "urgent.txt").record_id
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "in_progress",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    params = {
        "date": "2026-11-05", "month": "2026-11", "q": "shared",
        "phone": "4165551234", "gmail_id": "msg-", "sort": "oldest",
        "date_from": "2026-11-05", "date_to": "2026-11-05",
    }
    initial = client.get("/", query_string=params).get_data(as_text=True)
    initial_form = initial.split(
        '<form class="followup-filter" method="get">', 1
    )[1].split("</form>", 1)[0]
    fields = {
        name: html.unescape(value)
        for name, value in re.findall(
            r'<input type="hidden" name="([^"]+)" value="([^"]*)">', initial_form
        )
    }
    fields.update(priority="value:urgent", followup="in_progress")
    page = client.get("/", query_string=fields, follow_redirects=True).get_data(as_text=True)
    form = page.split('<form class="followup-filter" method="get">', 1)[1].split("</form>", 1)[0]
    assert '<legend>Priority type</legend>' in form
    assert '<legend>Follow-up</legend>' in form
    assert 'name="priority" value="value:urgent" checked' in form
    assert 'name="followup" value="in_progress" checked' in form
    assert form.count('type="submit"') == 1 and ">Filter</button>" in form
    assert "Elevated priorities" not in form and "Unrecognized priority" not in form
    assert "Priority messages only</button>" not in page
    assert "Shared urgent." in page
    assert "Shared normal." not in page and "Shared other." not in page

    href = html.unescape(re.search(r'class="clear-filters" href="([^"]+)"', form).group(1))
    clear_params = parse_qs(urlsplit(href).query)
    for key in ("date", "month", "q", "phone", "gmail_id", "sort", "date_from", "date_to"):
        assert clear_params[key] == [params[key]]
    assert "priority" not in clear_params and "followup" not in clear_params
    cleared = client.get(href).get_data(as_text=True)
    assert all(f"Shared {name}." in cleared for name in ("urgent", "normal", "other"))


def test_priority_choices_update_when_a_message_arrives(tmp_path):
    (tmp_path / "normal.txt").write_text(
        "Priority: Normal\nVoicemail date: November 05, 2026\n\nTranscript:\nExisting.",
        encoding="utf-8",
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert b'value="value:expedited"' not in client.get("/?date=2026-11-05").data
    (tmp_path / "urgent.txt").write_text(
        "Priority: Expedited\nVoicemail date: November 06, 2026\n\nTranscript:\nNew.",
        encoding="utf-8",
    )
    page = client.get(
        "/?date=2026-11-05&priority=value:expedited&find_latest=1", follow_redirects=True
    ).data
    assert b'name="priority" value="value:expedited" checked' in page
    assert b"Messages for 2026-11-06" in page
    assert b"New." in page and b"Existing." not in page


def test_followup_initializes_existing_as_completed_and_new_arrivals_as_new(tmp_path):
    existing = tmp_path / "existing.txt"
    existing.write_text(
        "Voicemail date: November 05, 2026\n\nTranscript:\nExisting message.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    assert client.get("/api/transcripts").get_json()[0]["followup_status"] == "completed"
    page = client.get("/?date=2026-11-05").data
    assert b"Follow-up: Completed" in page
    assert b"Start follow-up" in page

    (tmp_path / "new.txt").write_text(
        "Voicemail date: November 06, 2026\n\nTranscript:\nNew message.",
        encoding="utf-8",
    )
    statuses = {
        row["filename"]: row["followup_status"]
        for row in client.get("/api/transcripts").get_json()
    }
    assert statuses == {"existing.txt": "completed", "new.txt": "new"}
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert {
        row["filename"]: row["followup_status"]
        for row in restarted.get("/api/transcripts").get_json()
    } == statuses


def test_bulk_update_filters_status_and_dates_without_call_history(tmp_path):
    for name, date in (("inside", "December 21, 2026"), ("outside", "December 22, 2026")):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(tmp_path / "inside.txt").record_id
    for name in ("inside", "outside"):
        current_id = parse_transcript(tmp_path / f"{name}.txt").record_id
        assert client.post(f"/transcript/{current_id}/followup", data={
            "status": "in_progress", "note": "Keep this note.",
            "followup_token": webapp._action_token(app, current_id, "followup"),
        }).status_code == 302
    params = {
        "bulk_preview": "1", "bulk_source": "in_progress", "bulk_target": "new",
        "bulk_calls": "all", "bulk_date_from": "2026-12-21", "bulk_date_to": "2026-12-21",
    }
    page = client.get("/settings/followup-reset", query_string=params).get_data(as_text=True)
    assert "1 follow-up can be updated" in page
    preview = re.search(r'name="preview" value="([^"]+)"', page).group(1)
    token = webapp._action_token(app, "global", "reset-completed-followup")
    assert client.post("/settings/followup-reset", data={
        **params, "bulk_target": "completed", "preview": preview,
        "csrf_token": token, "confirm": "RESET",
    }).status_code == 400
    response = client.post("/settings/followup-reset", data={
        **params, "preview": preview, "csrf_token": token, "confirm": "RESET",
    }, follow_redirects=True)
    assert response.status_code == 200
    assert b"Updated 1 follow-up to New" in response.data
    assert {row["filename"]: row["followup_status"] for row in client.get("/api/transcripts").json} == {
        "inside.txt": "new", "outside.txt": "in_progress",
    }
    assert b"Keep this note." in client.get(f"/transcript/{record_id}").data


def test_bulk_update_can_select_later_voice_calls(tmp_path):
    for name, number in (
        ("called", "4165550101"), ("not-called", "4165550102"), ("uncertain", "4165550103"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Caller ID: {number}\nVoicemail date: December 21, 2026\n"
            "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    store = CallHistory(str(tmp_path))
    outgoing = {
        "Caller": "9055550100",
        "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:02:00 EST",
        "End time": "2026-Dec-21 09:03:00 EST",
    }
    store.import_csv(_call_csv(
        {**outgoing, "Receiving number": "4165550101", "Call duration": "00:00:10"},
        {**outgoing, "Receiving number": "4165550103", "Call duration": ""},
    ))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    params = {
        "bulk_preview": "1", "bulk_source": "completed", "bulk_target": "new",
        "bulk_calls": "with", "bulk_date_from": "", "bulk_date_to": "",
    }
    page = client.get("/settings/followup-reset", query_string=params).get_data(as_text=True)
    assert "1 follow-up can be updated" in page
    assert "1 cannot be checked reliably" in page
    preview = re.search(r'name="preview" value="([^"]+)"', page).group(1)
    assert client.post("/settings/followup-reset", data={
        **params, "preview": preview,
        "csrf_token": webapp._action_token(app, "global", "reset-completed-followup"),
        "confirm": "RESET",
    }).status_code == 302
    assert {row["filename"]: row["followup_status"] for row in client.get("/api/transcripts").json} == {
        "called.txt": "new", "not-called.txt": "completed", "uncertain.txt": "completed",
    }


def test_bulk_update_custom_status_and_shared_followup_across_dates(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    client.get("/")
    for name, date in (("first", "December 21, 2026"), ("second", "December 22, 2026")):
        (tmp_path / f"{name}.txt").write_text(
            "Gmail message ID: ABC123\nSource file: ABC123-voice.wav\n"
            f"Voicemail date: {date}\n\nTranscript:\nMessage.", encoding="utf-8",
        )
    assert client.post("/filter-values", data={
        "csrf_token": webapp._action_token(app, "global", "filter-values"),
        "category": "followup", "action": "add", "value": "Needs review",
    }).status_code == 302
    with sqlite3.connect(tmp_path / ".buzz-followup.sqlite3") as db:
        custom = db.execute(
            "SELECT status FROM followup_choices WHERE label = 'Needs review'"
        ).fetchone()[0]
    params = {
        "bulk_preview": "1", "bulk_source": "new", "bulk_target": custom,
        "bulk_calls": "all", "bulk_date_from": "2026-12-21", "bulk_date_to": "2026-12-21",
    }
    page = client.get("/settings/followup-reset", query_string=params).get_data(as_text=True)
    assert "1 follow-up can be updated" in page
    assert "including any outside the selected dates" in page
    preview = re.search(r'name="preview" value="([^"]+)"', page).group(1)
    assert client.post("/settings/followup-reset", data={
        **params, "preview": preview,
        "csrf_token": webapp._action_token(app, "global", "reset-completed-followup"),
        "confirm": "RESET",
    }).status_code == 302
    assert {
        row["filename"]: row["followup_status"] for row in client.get("/api/transcripts").json
    } == {"first.txt": custom, "second.txt": custom}


@pytest.mark.parametrize("params", [
    {"bulk_source": "invalid"}, {"bulk_target": "invalid"}, {"bulk_calls": "invalid"},
    {"bulk_source": "new", "bulk_target": "new"},
    {"bulk_date_from": "2026-12-22", "bulk_date_to": "2026-12-21"},
    {"bulk_date_from": "invalid"},
])
def test_bulk_update_rejects_invalid_filters(tmp_path, params):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    response = client.get("/settings/followup-reset", query_string={
        "bulk_preview": "1", "bulk_calls": "all", **params,
    })
    assert response.status_code == 400


def test_reset_completed_followups_without_later_voice_calls(tmp_path):
    for name, metadata in (
        ("zero", "Caller ID: 4165550101\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("answered", "Caller ID: 4165550102\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("same-minute", "Caller ID: 4165550103\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("invalid-duration", "Caller ID: 4165550104\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("fax", "Caller ID: 4165550105\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("no-call", "Caller ID: 4165550106\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("no-caller", "Voicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("no-time", "Caller ID: 4165550107"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"{metadata}\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Fax": "9055550102"})
    outgoing = {
        "Caller": "9055550100", "Calling/Receiving": "Calling",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    }
    store.import_csv(_call_csv(
        {**outgoing, "Receiving number": "4165550101", "Call duration": "00:00:00"},
        {**outgoing, "Receiving number": "4165550102", "Call duration": "00:00:10"},
        {**outgoing, "Receiving number": "4165550103",
         "Start time": "2026-Dec-21 09:00:30 EST", "Call duration": "00:00:10"},
        {**outgoing, "Receiving number": "4165550104", "Call duration": ""},
        {**outgoing, "Caller": "9055550102", "Receiving number": "4165550105"},
    ))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(tmp_path / "zero.txt").record_id
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "completed", "note": "Keep this note.",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    with sqlite3.connect(tmp_path / ".buzz-followup.sqlite3") as db:
        db.execute(
            "INSERT INTO called_patient_calls (key, last_start) VALUES (?, ?)",
            (json.dumps(["path", "zero.txt"]), "2026-12-21 09:01:00"),
        )
    assert app.test_client().get("/settings/followup-reset").status_code == 302
    settings = client.get("/settings?date=2026-12-21").get_data(as_text=True)
    assert "Review completed follow-ups" not in settings
    messages = client.get("/?date=2026-12-21").get_data(as_text=True)
    assert re.search(r'>Reports</a>\s*<a class="settings-button" href="[^"]+">Bulk Update</a>', messages)
    preview = client.get("/settings/followup-reset?bulk_preview=1").get_data(as_text=True)
    assert "3 follow-ups can be updated" in preview
    assert all(row["followup_status"] == "completed" for row in client.get("/api/transcripts").json)
    url = "/settings/followup-reset"
    assert client.post(url, data={"csrf_token": "wrong", "confirm": "RESET"}).status_code == 400
    token = webapp._action_token(app, "global", "reset-completed-followup")
    assert client.post(url, data={"csrf_token": token}).status_code == 400
    match = re.search(r'name="preview" value="([^"]+)"', preview)
    assert match is not None
    data = {"csrf_token": token, "confirm": "RESET", "preview": match.group(1)}
    response = client.post(url, data=data, follow_redirects=True)
    assert b"Updated 3 follow-ups to New" in response.data
    statuses = {
        row["filename"]: row["followup_status"]
        for row in client.get("/api/transcripts").json
    }
    assert statuses == {
        "zero.txt": "new", "fax.txt": "new", "no-call.txt": "new",
        "answered.txt": "completed", "same-minute.txt": "completed",
        "invalid-duration.txt": "completed", "no-caller.txt": "completed",
        "no-time.txt": "completed",
    }
    assert b"Keep this note." in client.get(f"/transcript/{record_id}").data
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert {
        row["filename"]: row["followup_status"]
        for row in restarted.get("/api/transcripts").json
    } == statuses
    assert client.post(url, data=data).status_code == 400
    store.import_csv(_call_csv({
        **outgoing, "Receiving number": "4165550101",
        "Start time": "2026-Dec-21 09:05:00 EST",
        "End time": "2026-Dec-21 09:06:00 EST", "Call duration": "00:00:00",
    }))
    assert {
        row["filename"]: row["followup_status"]
        for row in client.get("/api/transcripts").json
    }["zero.txt"] == "called_patient"
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "completed", "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    assert {
        row["filename"]: row["followup_status"]
        for row in client.get("/api/transcripts").json
    }["zero.txt"] == "completed"


def test_followup_reset_rejects_stale_preview(tmp_path):
    for number in ("4165550101", "4165550102"):
        (tmp_path / f"{number}.txt").write_text(
            f"Caller ID: {number}\nVoicemail date: December 21, 2026\n"
            "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    store = CallHistory(str(tmp_path))
    store.import_csv(_call_csv({"Calling/Receiving": "Calling", "Call duration": "00:00:00"}))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/settings/followup-reset?bulk_preview=1").get_data(as_text=True)
    match = re.search(r'name="preview" value="([^"]+)"', page)
    assert match is not None
    record = parse_transcript(tmp_path / "4165550101.txt")
    assert client.post(f"/transcript/{record.record_id}/followup", data={
        "status": "in_progress", "followup_token": webapp._action_token(app, record.record_id, "followup"),
    }).status_code == 302
    response = client.post("/settings/followup-reset", data={
        "csrf_token": webapp._action_token(app, "global", "reset-completed-followup"),
        "preview": match.group(1), "confirm": "RESET",
    })
    assert response.status_code == 400
    assert b"Follow-ups changed" in response.data
    assert {row["followup_status"] for row in client.get("/api/transcripts").json} == {
        "in_progress", "completed",
    }


def test_followup_reset_requires_imported_call_records(tmp_path):
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    assert client.get("/settings/followup-reset").status_code == 200
    response = client.get("/settings/followup-reset?bulk_preview=1")
    assert response.status_code == 400
    assert b"Import call records" in response.data
    assert b'role="alert"' in response.data
    assert b'All, regardless of calls' in response.data
    assert client.get("/api/transcripts").json[0]["followup_status"] == "completed"
    CallHistory(str(tmp_path)).metrics()
    assert client.get("/settings/followup-reset?bulk_preview=1").status_code == 400


def test_followup_reset_uses_precise_received_time_and_preserves_shared_state(tmp_path):
    for name, metadata in (
        ("before", "Caller ID: 4165550101\nReceived date: 2026-12-21 09:00:30"),
        ("same", "Caller ID: 4165550102\nReceived date: 2026-12-21 09:00:30"),
        ("after", "Caller ID: 4165550103\nReceived date: 2026-12-21 09:00:30"),
        ("duplicate-a", "Gmail message ID: ABC123\nSource file: ABC123-voice.wav\n"
                        "Caller ID: 4165550104\nReceived date: 2026-12-21 09:00:30"),
        ("duplicate-b", "Gmail message ID: ABC123\nSource file: ABC123-voice.wav\n"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"{metadata}\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    store = CallHistory(str(tmp_path))
    outgoing = {
        "Caller": "9055550100", "Calling/Receiving": "Calling",
        "End time": "2026-Dec-21 09:01:00 EST",
    }
    store.import_csv(_call_csv(
        {**outgoing, "Receiving number": "4165550101", "Start time": "2026-Dec-21 09:00:15 EST"},
        {**outgoing, "Receiving number": "4165550102", "Start time": "2026-Dec-21 09:00:30 EST"},
        {**outgoing, "Receiving number": "4165550103", "Start time": "2026-Dec-21 09:00:31 EST"},
    ))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/settings/followup-reset?bulk_preview=1").get_data(as_text=True)
    assert "1 follow-up can be updated" in page
    preview = re.search(r'name="preview" value="([^"]+)"', page)
    assert preview is not None
    assert client.post("/settings/followup-reset", data={
        "csrf_token": webapp._action_token(app, "global", "reset-completed-followup"),
        "preview": preview.group(1), "confirm": "RESET",
    }).status_code == 302
    assert {row["filename"]: row["followup_status"] for row in client.get("/api/transcripts").json} == {
        "before.txt": "new", "same.txt": "completed", "after.txt": "completed",
        "duplicate-a.txt": "completed", "duplicate-b.txt": "completed",
    }


def test_outgoing_calls_automatically_mark_new_and_in_progress_matching_caller_ids(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    for name, metadata in (
        ("match", "Caller ID: 4165550101\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("same-minute", "Caller ID: 4165550102\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("before", "Caller ID: 4165550103\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("incoming", "Caller ID: 4165550104\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("no-time", "Caller ID: 4165550105\nVoicemail date: December 21, 2026"),
        ("extracted", "Extracted phone: 4165550106\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("completed", "Caller ID: 4165550107\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("in-progress", "Caller ID: 4165550108\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("pending-in-progress", "Caller ID: 4165550110\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
        ("received", "Caller ID: 4165550109\nReceived date: 2026-12-21 09:00:30"),
        ("business", "Caller ID: 9055550100\nVoicemail date: December 21, 2026\nVoicemail time: 9:00 AM"),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"{metadata}\n\nTranscript:\nMessage.", encoding="utf-8"
        )
    for name, status in (("completed", "completed"), ("in-progress", "in_progress"),
                         ("pending-in-progress", "in_progress")):
        record_id = parse_transcript(tmp_path / f"{name}.txt").record_id
        assert client.post(f"/transcript/{record_id}/followup", data={
            "status": status, "followup_token": webapp._action_token(app, record_id, "followup"),
        }).status_code == 302
    outgoing = {
        "Caller": "9055550100", "Calling/Receiving": "Calling",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    }
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100"})
    store.import_csv(_call_csv(
        *({**outgoing, "Receiving number": f"41655501{n:02d}",
           "Call duration": "00:00:00"} for n in (1, 5, 6, 7, 8, 9)),
        {**outgoing, "Receiving number": "4165550102", "Start time": "2026-Dec-21 09:00:30 EST"},
        {**outgoing, "Receiving number": "4165550103", "Start time": "2026-Dec-21 08:59:00 EST"},
        {**outgoing, "Receiving number": "4165550104", "Calling/Receiving": "Receiving"},
        {**outgoing, "Caller": "9055550101", "Receiving number": "9055550100"},
    ))
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    statuses = {
        row["filename"]: row["followup_status"]
        for row in client.get("/api/transcripts").get_json()
    }
    assert statuses == {
        "match.txt": "called_patient", "received.txt": "called_patient",
        "same-minute.txt": "new", "before.txt": "new", "incoming.txt": "new",
        "no-time.txt": "new", "extracted.txt": "new", "completed.txt": "completed",
        "in-progress.txt": "called_patient", "pending-in-progress.txt": "in_progress",
        "business.txt": "new",
    }
    page = client.get("/?date=2026-12-21&followup=called_patient").get_data(as_text=True)
    assert "Follow-up: Called Patient" in page
    assert "A call attempt does not confirm an answer." in page
    assert '<option value="called_patient" selected>Called Patient</option>' in page
    record_id = parse_transcript(tmp_path / "match.txt").record_id
    assert b"Status: Called Patient" in client.get(f"/transcript/{record_id}").data


def test_call_import_immediately_updates_followup(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    csv = _call_csv({
        "Caller": "9055550100", "Receiving number": "4165550101",
        "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:02:00 EST",
        "End time": "2026-Dec-21 09:03:00 EST",
    })
    response = client.post("/calls/import", data={
        "csrf_token": webapp._action_token(app, "global", "import-calls"),
        "csv": (io.BytesIO(csv), "calls.csv"),
    })
    assert response.status_code == 302
    with sqlite3.connect(tmp_path / ".buzz-followup.sqlite3") as db:
        assert db.execute("SELECT status FROM states").fetchall() == [("called_patient",)]


@pytest.mark.parametrize("manual_status", ("new", "in_progress"))
def test_called_patient_preserves_manual_changes_until_a_later_call(tmp_path, manual_status):
    store = CallHistory(str(tmp_path))
    outgoing = {
        "Caller": "9055550100", "Receiving number": "4165550101",
        "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 09:02:00 EST",
        "End time": "2026-Dec-21 09:03:00 EST",
    }
    contents = _call_csv(outgoing)
    store.import_csv(contents)
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    message = tmp_path / "message.txt"
    message.write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    record_id = parse_transcript(message).record_id
    assert client.get("/api/transcripts").get_json()[0]["followup_status"] == "called_patient"
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": manual_status, "note": "Try again.",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    store.import_csv(contents)
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    record = restarted.get("/api/transcripts").get_json()[0]
    assert record["followup_status"] == manual_status
    assert b"Try again." in restarted.get(f"/transcript/{record_id}").data
    store.import_csv(_call_csv({
        **outgoing, "Start time": "2026-Dec-21 10:00:00 EST",
        "End time": "2026-Dec-21 10:01:00 EST",
    }))
    record = restarted.get("/api/transcripts").get_json()[0]
    assert record["followup_status"] == "called_patient"
    assert b"Try again." in restarted.get(f"/transcript/{record_id}").data


def test_incoming_reception_calls_update_followup_and_preserve_manual_changes(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Autoattendant": "9055550100", "Receptionist": "9055550101"})
    message = tmp_path / "message.txt"
    message.write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    record_id = parse_transcript(message).record_id
    outgoing = {
        "Caller": "9055550101", "Receiving number": "4165550101", "Calling/Receiving": "Calling",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    }
    incoming = {
        "Caller": "4165550101", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:04:00 EST", "End time": "2026-Dec-21 09:05:00 EST",
    }
    store.import_csv(_call_csv(outgoing))
    assert client.get("/api/transcripts").json[0]["followup_status"] == "called_patient"
    store.import_csv(_call_csv(incoming))
    assert client.get("/api/transcripts").json[0]["followup_status"] == "patient_called_reception"
    page = client.get("/?date=2026-12-21&followup=patient_called_reception").get_data(as_text=True)
    assert "Follow-up: Patient Called Reception" in page
    assert 'name="followup" value="patient_called_reception" checked' in page
    assert b"Status: Patient Called Reception" in client.get(f"/transcript/{record_id}").data
    assert b"Patient Called Reception" in client.get(
        "/reports?report=front_desk&report_followup=patient_called_reception&report_contacts=include"
    ).data
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "in_progress", "note": "Still needs review",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    store.import_csv(_call_csv(incoming))
    restarted_app = create_app(str(tmp_path), "admin", "secret")
    restarted = _logged_in(restarted_app)
    assert restarted.get("/api/transcripts").json[0]["followup_status"] == "in_progress"
    store.import_csv(_call_csv({
        **incoming, "Start time": "2026-Dec-21 10:00:00 EST",
        "End time": "2026-Dec-21 10:01:00 EST",
    }))
    assert restarted.get("/api/transcripts").json[0]["followup_status"] == "patient_called_reception"
    assert b"Still needs review" in restarted.get(f"/transcript/{record_id}").data
    assert restarted.post(f"/transcript/{record_id}/followup", data={
        "status": "completed", "followup_token": webapp._action_token(restarted_app, record_id, "followup"),
    }).status_code == 302
    store.import_csv(_call_csv({
        **incoming, "Start time": "2026-Dec-21 11:00:00 EST",
        "End time": "2026-Dec-21 11:01:00 EST",
    }))
    assert restarted.get("/api/transcripts").json[0]["followup_status"] == "completed"
    assert restarted.post(f"/transcript/{record_id}/followup", data={
        "status": "new", "followup_token": webapp._action_token(restarted_app, record_id, "followup"),
    }).status_code == 302
    assert restarted.get("/api/transcripts").json[0]["followup_status"] == "new"
    assert restarted.post(f"/transcript/{record_id}/followup", data={
        "status": "patient_called_reception",
        "followup_token": webapp._action_token(restarted_app, record_id, "followup"),
    }).status_code == 302
    assert restarted.get("/api/transcripts").json[0]["followup_status"] == "patient_called_reception"


def test_incoming_followup_respects_call_order_and_protected_statuses(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    for index, name in enumerate(
        ("later_incoming", "later_outgoing", "completed", "technician", "in_progress")
    ):
        path = tmp_path / f"{name}.txt"
        path.write_text(
            f"Caller ID: 41655501{index:02d}\nVoicemail date: December 21, 2026\n"
            "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
        )
        if name in ("completed", "technician", "in_progress"):
            record_id = parse_transcript(path).record_id
            assert client.post(f"/transcript/{record_id}/followup", data={
                "status": {"completed": "completed", "technician": "technician_required",
                           "in_progress": "in_progress"}[name],
                "followup_token": webapp._action_token(app, record_id, "followup"),
            }).status_code == 302
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Receptionist": "9055550101"})
    def call(caller, receiving, direction, time):
        return {
            "Caller": caller, "Receiving number": receiving, "Calling/Receiving": direction,
            "Start time": f"2026-Dec-21 {time}:00 EST",
            "End time": f"2026-Dec-21 {time}:30 EST",
        }
    store.import_csv(_call_csv(
        call("9055550101", "4165550100", "Calling", "09:02"),
        call("4165550100", "9055550101", "Receiving", "09:03"),
        call("4165550101", "9055550101", "Receiving", "09:02"),
        call("9055550101", "4165550101", "Calling", "09:03"),
        call("4165550102", "9055550101", "Receiving", "09:03"),
        call("4165550103", "9055550101", "Receiving", "09:03"),
        call("4165550104", "9055550101", "Receiving", "09:03"),
    ))
    statuses = {row["filename"]: row["followup_status"]
                for row in client.get("/api/transcripts").json}
    assert statuses == {
        "later_incoming.txt": "patient_called_reception", "later_outgoing.txt": "called_patient",
        "completed.txt": "completed", "technician.txt": "technician_required",
        "in_progress.txt": "patient_called_reception",
    }


def test_incoming_call_import_immediately_updates_followup(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    CallHistory(str(tmp_path)).save_business_lines({"Receptionist": "9055550101"})
    (tmp_path / "message.txt").write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    csv = _call_csv({
        "Caller": "4165550101", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    })
    assert client.post("/calls/import", data={
        "csrf_token": webapp._action_token(app, "global", "import-calls"),
        "csv": (io.BytesIO(csv), "calls.csv"),
    }).status_code == 302
    with sqlite3.connect(tmp_path / ".buzz-followup.sqlite3") as db:
        assert db.execute("SELECT status FROM states").fetchall() == [("patient_called_reception",)]


def test_followup_reset_does_not_reapply_an_old_incoming_reception_call(tmp_path):
    path = tmp_path / "message.txt"
    path.write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8"
    )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Receptionist": "9055550101"})
    store.import_csv(_call_csv({
        "Caller": "4165550101", "Receiving number": "9055550101",
        "Start time": "2026-Dec-21 09:02:00 EST", "End time": "2026-Dec-21 09:03:00 EST",
    }))
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/settings/followup-reset?bulk_preview=1").get_data(as_text=True)
    assert "1 follow-up can be updated" in page
    preview = re.search(r'name="preview" value="([^"]+)"', page).group(1)
    assert client.post("/settings/followup-reset", data={
        "csrf_token": webapp._action_token(app, "global", "reset-completed-followup"),
        "preview": preview, "confirm": "RESET",
    }).status_code == 302
    assert client.get("/api/transcripts").json[0]["followup_status"] == "new"


def test_followup_status_notes_and_filters(tmp_path):
    (tmp_path / "existing.txt").write_text(
        "Priority: High\nVoicemail date: November 05, 2026\n\nTranscript:\nExisting.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    new = tmp_path / "new.txt"
    new.write_text(
        "Priority: High\nVoicemail date: November 06, 2026\n\nTranscript:\nNew.",
        encoding="utf-8",
    )
    record_id = parse_transcript(new).record_id
    token = webapp._action_token(app, record_id, "followup")
    url = f"/transcript/{record_id}/followup?date=2026-11-06&followup=new"
    assert client.post(url, data={"status": "in_progress"}).status_code == 400
    assert client.post(url, data={
        "status": "invalid", "followup_token": token,
    }).status_code == 400
    assert client.post(url, data={
        "status": "new", "note": "x" * 2001, "followup_token": token,
    }).status_code == 400
    assert client.get("/?followup=invalid").status_code == 400
    assert client.get("/api/transcripts?followup=invalid").status_code == 400
    assert client.post(url, data={
        "status": "in_progress", "followup_token": token,
    }).status_code == 302
    assert client.post(url, data={
        "status": "in_progress", "note": "Called <back>.",
        "followup_token": token, "return_to": "detail",
    }).location.endswith(f"/transcript/{record_id}?date=2026-11-06&followup=new")
    assert b"Called &lt;back&gt;." in client.get(f"/transcript/{record_id}").data
    assert client.post(url, data={
        "status": "completed", "followup_token": token,
    }).status_code == 302
    assert b"Called &lt;back&gt;." in client.get(f"/transcript/{record_id}").data

    page = client.get(
        "/?date=2026-11-06&month=2026-11&priority=high&followup=completed"
    ).data
    assert b"Existing." not in page and b"New." in page
    assert b'aria-label="2026-11-05, 1 transcripts"' in page
    assert b'aria-label="2026-11-06, 1 transcripts"' in page
    assert b"followup=completed" in page
    assert {
        row["filename"] for row in client.get(
            "/api/transcripts?priority=high&followup=completed"
            "&date_from=2026-11-06&date_to=2026-11-06"
        ).get_json()
    } == {"new.txt"}
    assert client.get("/api/transcripts?followup=in_progress").get_json() == []
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert b"Called &lt;back&gt;." in restarted.get(f"/transcript/{record_id}").data


def test_followup_survives_gmail_reprocessing_and_distinguishes_attachments(tmp_path):
    original = tmp_path / "original.txt"
    metadata = "Gmail message ID: message-1\nSource file: C:\\temp\\message-1-voice.mp3"
    original.write_text(f"{metadata}\n\nTranscript:\nOriginal.", encoding="utf-8")
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(original).record_id
    token = webapp._action_token(app, record_id, "followup")
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "in_progress", "note": "Awaiting callback.", "followup_token": token,
    }).status_code == 302
    original.unlink()
    replacement = tmp_path / "replacement.txt"
    replacement.write_text(
        "Gmail message ID: message-1\nSource file: /tmp/message-1-voice.mp3"
        "\n\nTranscript:\nReplacement.",
        encoding="utf-8",
    )
    other = tmp_path / "other.txt"
    other.write_text(
        "Gmail message ID: message-1\nSource file: message-1-other.mp3"
        "\n\nTranscript:\nOther attachment.",
        encoding="utf-8",
    )
    records = {row["filename"]: row for row in client.get("/api/transcripts").get_json()}
    assert records["replacement.txt"]["followup_status"] == "in_progress"
    assert records["other.txt"]["followup_status"] == "new"
    assert b"Awaiting callback." in client.get(
        f"/transcript/{parse_transcript(replacement).record_id}"
    ).data


def test_followup_moves_with_transcript_folder(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    path = source / "voicemail.txt"
    path.write_text("Transcript text.", encoding="utf-8")
    app = create_app(str(source), "admin", "secret")
    client = _logged_in(app)
    record_id = parse_transcript(path).record_id
    assert client.post(f"/transcript/{record_id}/followup", data={
        "status": "in_progress", "note": "Contact later.",
        "followup_token": webapp._action_token(app, record_id, "followup"),
    }).status_code == 302
    moved = tmp_path / "moved"
    shutil.copytree(source, moved)
    other = _logged_in(create_app(str(moved), "admin", "secret"))
    assert other.get("/api/transcripts").get_json()[0]["followup_status"] == "in_progress"
    assert b"Contact later." in other.get(
        f"/transcript/{parse_transcript(moved / 'voicemail.txt').record_id}"
    ).data


def test_deleting_transcript_removes_its_followup_when_no_duplicate_remains(tmp_path):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    content = "Gmail message ID: message-1\nSource file: voice.mp3\n\nTranscript:\nMessage."
    first.write_text(content, encoding="utf-8")
    second.write_text(content, encoding="utf-8")
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    first_id = parse_transcript(first).record_id
    second_id = parse_transcript(second).record_id
    assert client.post(f"/transcript/{first_id}/followup", data={
        "status": "in_progress", "note": "Private note.",
        "followup_token": webapp._action_token(app, first_id, "followup"),
    }).status_code == 302
    for record_id in (first_id, second_id):
        assert client.post(f"/transcript/{record_id}/delete", data={
            "confirm": "DELETE", "delete_token": webapp._delete_token(app, record_id),
        }).status_code == 302
        if record_id == first_id:
            assert b"Private note." in client.get(f"/transcript/{second_id}").data
    with sqlite3.connect(tmp_path / ".buzz-followup.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM states").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("date_from=2026-11-06", {"later.txt"}),
        ("date_to=2026-11-05", {"earlier.txt"}),
    ],
)
def test_date_range_supports_single_bound_and_excludes_undated(tmp_path, params, expected):
    for name, date in (("earlier", "November 05, 2026"), ("later", "November 06, 2026")):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\n\nTranscript:\n{name}.", encoding="utf-8"
        )
    (tmp_path / "undated.txt").write_text("Undated.", encoding="utf-8")
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert {
        record["filename"] for record in client.get(f"/api/transcripts?{params}").get_json()
    } == expected


def test_priority_filter_selects_latest_or_undated_match(tmp_path):
    (tmp_path / "undated.txt").write_text(
        "Priority: Urgent\n\nTranscript:\nUndated message.", encoding="utf-8"
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get(
        "/?date=2026-11-05&priority=high&find_latest=1", follow_redirects=True
    ).data
    assert b"Undated messages" in page
    assert b"Undated message." in page
    (tmp_path / "dated.txt").write_text(
        "Priority: High\nVoicemail date: November 06, 2026\n\n"
        "Transcript:\nDated message.",
        encoding="utf-8",
    )
    page = client.get(
        "/?date=2026-11-05&priority=high&find_latest=1", follow_redirects=True
    ).data
    assert b"Messages for 2026-11-06" in page
    assert b"Dated message." in page


@pytest.mark.parametrize("params", [
    "date_from=2026-02-30", "date_to=20261105",
    "date_from=2026-11-07&date_to=2026-11-05", "priority=invalid",
    "priority=value:",
])
def test_invalid_message_filters_are_rejected(tmp_path, params):
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert client.get(f"/?{params}").status_code == 400
    assert client.get(f"/api/transcripts?{params}").status_code == 400


@pytest.mark.parametrize("time", ["", "invalid"])
def test_sort_uses_received_time_when_voicemail_time_unavailable(tmp_path, time, caplog):
    (tmp_path / "fallback.txt").write_text(
        "Received date: 2026-11-06 12:00:00-05:00\n"
        f"Voicemail date: November 05, 2026\nVoicemail time: {time}\n\n"
        "Transcript:\nFallback.",
        encoding="utf-8",
    )
    (tmp_path / "afternoon.txt").write_text(
        "Received date: 2026-11-05 11:00:00-05:00\n"
        "Voicemail date: November 05, 2026\nVoicemail time: 01:53 PM\n\n"
        "Transcript:\nAfternoon.",
        encoding="utf-8",
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/?date=2026-11-05").data
    assert page.index(b"Afternoon.") < page.index(b"Fallback.")
    if time:
        assert "Invalid voicemail time" in caplog.text


def test_calendar_refreshes_cached_date_when_transcript_is_unchanged(tmp_path):
    (tmp_path / "voicemail.txt").write_text(
        "Received date: 2026-11-05 14:00:00-05:00\n"
        "Voicemail date: November 03, 2026\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    index = webapp.TranscriptIndex(str(tmp_path))
    index.search("", "", "")
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE transcripts SET calendar_date = '2026-11-05'")
    refreshed = webapp.TranscriptIndex(str(tmp_path))
    assert len(refreshed.calendar("", "", datetime.date(2026, 11, 3))[0]) == 1
    assert refreshed.calendar("", "", datetime.date(2026, 11, 5))[0] == []


def test_calendar_falls_back_when_voicemail_date_is_invalid(tmp_path, caplog):
    (tmp_path / "voicemail.txt").write_text(
        "Received date: 2026-11-05 14:00:00-05:00\n"
        "Voicemail date: November 99, 2026\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    index = webapp.TranscriptIndex(str(tmp_path))
    assert len(index.calendar("", "", datetime.date(2026, 11, 5))[0]) == 1
    assert "Invalid voicemail date" in caplog.text


def test_legacy_transcript_uses_file_time_for_transcribed_date(tmp_path):
    transcript_path = tmp_path / "old.txt"
    transcript_path.write_text(
        "Email date: 2026-11-04 12:00:00-05:00\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    modified_timestamp = datetime.datetime(
        2026, 11, 6, 9, 0,
        tzinfo=datetime.timezone(datetime.timedelta(hours=-5)),
    ).timestamp()
    os.utime(transcript_path, (modified_timestamp, modified_timestamp))
    record = parse_transcript(transcript_path)
    expected_transcribed_date = datetime.datetime.fromtimestamp(
        modified_timestamp
    ).astimezone().isoformat(" ", timespec="seconds")
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    for path in ("/?date=2026-11-04", f"/transcript/{record.record_id}"):
        response = client.get(path)
        assert b"Transcribed date" in response.data
        assert expected_transcribed_date.encode() in response.data
        assert b"Email date" not in response.data
        assert b"Received date" not in response.data


def test_legacy_transcription_date_uses_recorded_filename_timestamp(tmp_path):
    path = tmp_path / "voicemail (transcribed on 05-Nov-2026 14-37-00).txt"
    path.write_text("Priority: Normal\n\nTranscript:\nMessage.", encoding="utf-8")
    assert parse_transcript(path).transcribed_date == "2026-11-05 14:37:00"
    path.write_text(
        "Transcribed date: 2026-11-06 09:00:00-05:00\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    assert parse_transcript(path).transcribed_date == "2026-11-06 09:00:00-05:00"


def test_invalid_filename_transcription_date_uses_file_time(tmp_path, caplog):
    path = tmp_path / "voicemail (transcribed on 99-Nov-2026 14-37-00).txt"
    path.write_text("Transcript:\nMessage.", encoding="utf-8")
    expected = datetime.datetime.fromtimestamp(
        path.stat().st_mtime
    ).astimezone().isoformat(" ", timespec="seconds")
    assert parse_transcript(path).transcribed_date == expected
    assert "Invalid transcription date" in caplog.text


def test_old_cached_records_remain_readable_and_are_refreshed(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Email date: 2026-11-04 12:00:00-05:00\n"
        "Received date: 2026-11-05 14:00:00-05:00\n\nTranscript:\nMessage.",
        encoding="utf-8",
    )
    index = webapp.TranscriptIndex(str(tmp_path))
    index.search("", "", "")
    with sqlite3.connect(index.path) as db:
        data = json.loads(db.execute("SELECT data FROM transcripts").fetchone()[0])
        for field in ("received_date", "voicemail_date", "voicemail_time"):
            del data[field]
        db.execute(
            "UPDATE transcripts SET data = ?, calendar_date = ?, email_date = ?",
            (json.dumps(data), "2026-11-04", data["email_date"]),
        )
    assert index.search("", "", "")[0].received_date == ""
    refreshed = webapp.TranscriptIndex(str(tmp_path))
    assert refreshed.search("", "", "")[0].received_date == "2026-11-05 14:00:00-05:00"
    assert len(refreshed.calendar("", "", datetime.date(2026, 11, 5))[0]) == 1


def test_staged_reprocessing_transcripts_are_not_listed(tmp_path):
    staged = tmp_path / ".buzz-gmail-reprocess-pending" / "partial.txt"
    staged.parent.mkdir()
    staged.write_text("Gmail message ID: test\n\nTranscript:\npartial", encoding="utf-8")
    assert load_transcripts(str(tmp_path)) == []
    assert webapp.TranscriptIndex(str(tmp_path)).search("", "", "") == []


def test_index_reuses_unchanged_files_and_tracks_changes(tmp_path, monkeypatch):
    transcript = tmp_path / "voicemail.txt"
    transcript.write_text("First message", encoding="utf-8")
    original_parse = webapp.parse_transcript
    reads = []

    def track_parse(path):
        reads.append(path)
        return original_parse(path)

    monkeypatch.setattr(webapp, "parse_transcript", track_parse)
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert client.get("/api/transcripts").get_json()[0]["transcript"] == (
        "First message"
    )
    assert len(reads) == 1
    assert client.get("/health").get_json()["transcript_count"] == 1
    assert len(reads) == 1

    before = transcript.stat()
    transcript.write_text("Other message", encoding="utf-8")
    os.utime(transcript, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    added = tmp_path / "nested" / "new.txt"
    added.parent.mkdir()
    added.write_text("Another voicemail", encoding="utf-8")
    results = client.get("/api/transcripts").get_json()
    assert {record["transcript"] for record in results} == {"Other message", "Another voicemail"}
    assert len(reads) == 3

    removed_id = original_parse(transcript).record_id
    transcript.unlink()
    assert client.get(f"/transcript/{removed_id}").status_code == 404
    assert client.get("/health").get_json()["transcript_count"] == 1
    assert len(reads) == 3


def test_message_requests_refresh_changed_files_without_folder_scans(tmp_path, monkeypatch):
    transcript = tmp_path / "voicemail.txt"
    transcript.write_text(
        "Voicemail date: November 05, 2026\n\nTranscript:\nFirst message.",
        encoding="utf-8",
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    original_paths = webapp.transcript_paths
    checks = []

    def track_paths(directory):
        checks.append(directory)
        return original_paths(directory)

    monkeypatch.setattr(webapp, "transcript_paths", track_paths)
    events = client.application.extensions["transcript_events"]
    with client.application.app_context():
        page = client.get("/?date=2026-11-05")
        assert b"First message." in page.data
        assert not checks

        revision = events.revision
        transcript.write_text(
            "Voicemail date: November 05, 2026\n\nTranscript:\nUpdated message.",
            encoding="utf-8",
        )
        assert events.wait(revision, 5) != revision
        page = client.get("/?date=2026-11-05")
        assert b"Updated message." in page.data
        assert not checks

        revision = events.revision
        transcript.unlink()
        assert events.wait(revision, 5) != revision
        page = client.get("/?date=2026-11-05")
        assert b"Updated message." not in page.data
        assert not checks


def test_index_retries_changes_after_failed_snapshot_and_scans_if_watcher_stops(
    tmp_path, monkeypatch, caplog,
):
    from watchdog.events import FileModifiedEvent

    transcript = tmp_path / "message.txt"
    transcript.write_text("Old message.", encoding="utf-8")
    events = webapp.TranscriptEvents(str(tmp_path), 3)
    events.start()
    index = webapp.TranscriptIndex(str(tmp_path), events)
    try:
        assert index.search("", "", "")[0].transcript == "Old message."
        transcript.write_text("Updated message.", encoding="utf-8")
        events.on_any_event(FileModifiedEvent(str(transcript)))
        refresh_paths = index._refresh_paths
        monkeypatch.setattr(
            index, "_refresh_paths",
            lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("disk unavailable")),
        )
        with pytest.raises(webapp.WebAppError, match="disk unavailable"):
            index.count()
        monkeypatch.setattr(index, "_refresh_paths", refresh_paths)
        assert index.search("", "", "")[0].transcript == "Updated message."

        events.close()
        transcript.write_text("Changed while stopped.", encoding="utf-8")
        assert index.search("", "", "")[0].transcript == "Changed while stopped."
        assert "watcher stopped; scanning on requests" in caplog.text
    finally:
        events.close()


def test_index_recovery_scan_finds_a_missed_filesystem_event(tmp_path, monkeypatch):
    class MissedEvents:
        def is_running(self):
            return True

        def take_changes(self):
            return set(), False

        def restore_changes(self, paths, full_scan):
            raise AssertionError("unexpected snapshot failure")

    transcript = tmp_path / "message.txt"
    transcript.write_text("Old message.", encoding="utf-8")
    clock = [1000.0]
    monkeypatch.setattr(webapp.time, "monotonic", lambda: clock[0])
    index = webapp.TranscriptIndex(str(tmp_path), MissedEvents())
    assert index.search("", "", "")[0].transcript == "Old message."
    transcript.write_text("New message.", encoding="utf-8")
    assert index.search("", "", "")[0].transcript == "Old message."
    clock[0] += index.FULL_RESCAN_SECONDS
    assert index.search("", "", "")[0].transcript == "New message."
    index.close()


def test_direct_record_lookups_check_files_before_delayed_watcher_events(tmp_path, monkeypatch):
    transcript = tmp_path / "message.txt"
    transcript.write_text("Old message.", encoding="utf-8")
    events = webapp.TranscriptEvents(str(tmp_path), 3)
    events.start()
    index = webapp.TranscriptIndex(str(tmp_path), events)
    try:
        record_id = index.search("", "", "")[0].record_id
        monkeypatch.setattr(events, "take_changes", lambda: (set(), False))
        transcript.write_text("Updated message.", encoding="utf-8")
        assert index.get(record_id).transcript == "Updated message."
        transcript.unlink()
        assert index.records_by_id([record_id]) == {}
    finally:
        events.close()
        index.close()


def test_directory_move_forces_index_recovery_scan(tmp_path):
    from watchdog.events import DirMovedEvent

    source = tmp_path / "old"
    source.mkdir()
    (source / "message.txt").write_text("Message.", encoding="utf-8")
    destination = tmp_path / "new"
    events = webapp.TranscriptEvents(str(tmp_path), 3)
    events.start()
    index = webapp.TranscriptIndex(str(tmp_path), events)
    try:
        assert Path(index.search("", "", "")[0].path) == source / "message.txt"
        source.rename(destination)
        events.on_any_event(DirMovedEvent(str(source), str(destination)))
        assert Path(index.search("", "", "")[0].path) == destination / "message.txt"
    finally:
        events.close()
        index.close()


def test_followup_matching_repeats_only_when_inputs_change(tmp_path, monkeypatch):
    transcript = tmp_path / "message.txt"
    transcript.write_text(
        "Caller ID: 4165550101\nVoicemail date: December 21, 2026\n"
        "Voicemail time: 9:00 AM\n\nTranscript:\nMessage.", encoding="utf-8",
    )
    store = CallHistory(str(tmp_path))
    store.save_business_lines({"Receptionist": "9055550101"})
    index = webapp.TranscriptIndex(str(tmp_path))
    matches = []
    original = index._mark_called_patients

    def match(db):
        matches.append(1)
        original(db)

    monkeypatch.setattr(index, "_mark_called_patients", match)
    index.count()
    assert index.update_followup(parse_transcript(transcript).record_id, "new", "") is True
    index.count()
    index.count()
    before = len(matches)
    index.count()
    assert len(matches) == before

    store.import_csv(_call_csv({
        "Caller": "9055550101", "Receiving number": "4165550101",
        "Calling/Receiving": "Calling", "Start time": "2026-Dec-21 10:00:00 EST",
    }))
    assert index.search("", "", "")[0].followup_status == "called_patient"
    assert len(matches) == before + 1
    index.count()
    before = len(matches)
    index.count()
    assert len(matches) == before

    with sqlite3.connect(index.followup_path) as db:
        db.execute("UPDATE states SET status = 'new'")
    index.count()
    assert len(matches) == before + 1


def test_failed_snapshot_retries_refresh_in_same_request(tmp_path, monkeypatch):
    (tmp_path / "voicemail.txt").write_text("Message", encoding="utf-8")
    index = webapp.TranscriptIndex(str(tmp_path))
    app = create_app(str(tmp_path), "admin", "secret")
    original_refresh = index._refresh
    checks = []

    def track_refresh(db, full_scan):
        checks.append(full_scan)
        original_refresh(db, full_scan)

    monkeypatch.setattr(index, "_refresh", track_refresh)
    with app.test_request_context():
        with pytest.raises(ValueError, match="abort transaction"):
            with index._snapshot():
                raise ValueError("abort transaction")
        assert index.count() == 1
        assert checks == [True, True]


def test_live_message_events_detect_files_and_followup_changes(tmp_path):
    transcript = tmp_path / "existing.txt"
    transcript.write_text("Transcript:\nExisting message.", encoding="utf-8")
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    events = app.extensions["transcript_events"]
    response = client.get("/api/message-events", buffered=False)
    try:
        assert response.status_code == 200
        assert response.mimetype == "text/event-stream"
        assert next(response.response) == b"data: changed\n\n"
        record_id = parse_transcript(transcript).record_id
        assert client.post(f"/transcript/{record_id}/followup", data={
            "status": "in_progress", "note": "",
            "followup_token": webapp._action_token(app, record_id, "followup"),
        }).status_code == 302
        assert next(response.response) == b"data: changed\n\n"

        revision = events.revision
        (tmp_path / "voicemail.txt").write_text("Transcript:\nNew message.", encoding="utf-8")
        assert events.wait(revision, 5) != revision
        assert next(response.response) == b"data: changed\n\n"
    finally:
        response.close()
        events.close()


def test_live_message_events_ignore_staging_and_other_files(tmp_path):
    from watchdog.events import DirModifiedEvent, FileCreatedEvent, FileMovedEvent

    events = webapp.TranscriptEvents(str(tmp_path), 3)
    staged = tmp_path / ".buzz-gmail-reprocess-pending" / "message.txt"
    events.on_any_event(FileCreatedEvent(str(staged)))
    events.on_any_event(FileCreatedEvent(str(tmp_path / "other.sqlite3")))
    events.on_any_event(DirModifiedEvent(str(tmp_path)))
    assert events.revision == 0

    events.on_any_event(FileMovedEvent(str(staged), str(tmp_path / "message.txt")))
    assert events.revision == 1


def test_transcript_event_backlog_is_bounded_and_recovers_after_overflow(tmp_path):
    from watchdog.events import FileCreatedEvent

    events = webapp.TranscriptEvents(str(tmp_path), 3)
    for index in range(4096):
        events.on_any_event(FileCreatedEvent(str(tmp_path / f"{index}.txt")))
    assert len(events.pending_paths) == 4096
    assert not events.needs_full_scan

    events.on_any_event(FileCreatedEvent(str(tmp_path / "0.txt")))
    assert len(events.pending_paths) == 4096
    assert not events.needs_full_scan
    events.on_any_event(FileCreatedEvent(str(tmp_path / "overflow.txt")))
    assert not events.pending_paths
    assert events.needs_full_scan
    revision = events.revision
    events.on_any_event(FileCreatedEvent(str(tmp_path / "later.txt")))
    assert events.revision == revision + 1
    assert not events.pending_paths

    assert events.take_changes() == (set(), True)
    events.on_any_event(FileCreatedEvent(str(tmp_path / "during-scan.txt")))
    assert events.take_changes() == ({Path("during-scan.txt")}, False)


def test_overflow_recovery_finds_added_and_removed_transcripts(tmp_path, monkeypatch):
    from watchdog.events import FileCreatedEvent, FileDeletedEvent

    old = tmp_path / "old.txt"
    old.write_text("Old.", encoding="utf-8")
    events = webapp.TranscriptEvents(str(tmp_path), 3)
    monkeypatch.setattr(events, "is_running", lambda: True)
    monkeypatch.setattr(events, "MAX_PENDING_PATHS", 1, raising=False)
    index = webapp.TranscriptIndex(str(tmp_path), events)
    try:
        assert [record.transcript for record in index.search("", "", "")] == ["Old."]
        old.unlink()
        new = tmp_path / "new.txt"
        new.write_text("New.", encoding="utf-8")
        events.on_any_event(FileDeletedEvent(str(old)))
        events.on_any_event(FileCreatedEvent(str(new)))
        assert events.needs_full_scan
        assert [record.transcript for record in index.search("", "", "")] == ["New."]
        assert events.take_changes() == (set(), False)
    finally:
        index.close()


def test_restored_paths_obey_backlog_limit_and_preserve_full_scan(tmp_path, monkeypatch):
    from watchdog.events import FileCreatedEvent

    events = webapp.TranscriptEvents(str(tmp_path), 3)
    monkeypatch.setattr(events, "MAX_PENDING_PATHS", 2, raising=False)
    events.on_any_event(FileCreatedEvent(str(tmp_path / "one.txt")))
    paths, full_scan = events.take_changes()
    events.on_any_event(FileCreatedEvent(str(tmp_path / "two.txt")))
    events.on_any_event(FileCreatedEvent(str(tmp_path / "three.txt")))
    events.restore_changes(paths, full_scan)
    assert events.take_changes() == (set(), True)

    events.on_any_event(FileCreatedEvent(str(tmp_path / "during-scan.txt")))
    events.restore_changes(set(), True)
    assert events.take_changes() == (set(), True)


def test_live_message_events_require_auth_and_limit_connections(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret", max_live_pages=3)
    assert app.test_client().get("/api/message-events").status_code == 401
    client = _logged_in(app)
    events = app.extensions["transcript_events"]
    responses = []
    try:
        for _ in range(3):
            response = client.get("/api/message-events", buffered=False)
            responses.append(response)
            assert response.status_code == 200
        assert client.get("/api/message-events").status_code == 503
        assert client.get("/health").status_code == 200
        responses.pop().close()
        replacement = client.get("/api/message-events", buffered=False)
        responses.append(replacement)
        assert replacement.status_code == 200
    finally:
        for response in responses:
            response.close()
        events.close()


def test_live_message_connection_released_promptly_on_disconnect(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret", max_live_pages=1)
    client = _logged_in(app)
    cookie = client.get_cookie(app.config["SESSION_COOKIE_NAME"])
    assert cookie is not None
    events = app.extensions["transcript_events"]
    server = create_server(app, host="127.0.0.1", port=0, threads=2, asyncore_loop_timeout=0.1)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(3):
            with socket.create_connection(
                ("127.0.0.1", int(server.effective_port)), timeout=5
            ) as connection:
                connection.sendall(
                    b"GET /api/message-events HTTP/1.1\r\nHost: localhost\r\nCookie: "
                    + f"{cookie.key}={cookie.value}".encode()
                    + b"\r\n\r\n"
                )
                assert b"200 OK" in connection.recv(4096)
                assert len(events.connections()) == 1
                connection.shutdown(socket.SHUT_RDWR)

            deadline = time.monotonic() + 4
            while events.connections() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert len(events.connections()) == 0
    finally:
        events.publish()
        server.task_dispatcher.shutdown()
        server.close()
        thread.join(timeout=5)
        events.close()
        app.extensions["transcript_index"].close()


def test_live_message_events_end_after_logout(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    events = app.extensions["transcript_events"]
    response = client.get("/api/message-events", buffered=False)
    try:
        assert next(response.response) == b"data: changed\n\n"
        assert client.post("/logout", data={
            "csrf_token": webapp._action_token(app, "global", "logout"),
        }).status_code == 302
        events.publish()
        assert next(response.response, None) is None
    finally:
        response.close()
        events.close()


def test_index_detects_backfilled_caller_id_with_preserved_mtime(tmp_path, monkeypatch):
    from buzz.gmail_priority import backfill_caller_ids

    path = tmp_path / "voicemail.txt"
    path.write_text("Gmail message ID: message-1\n\nTranscript:\nMessage.", encoding="utf-8")
    index = webapp.TranscriptIndex(str(tmp_path))
    assert index.search("", "", "")[0].caller_id == ""
    mtime = path.stat().st_mtime_ns
    monkeypatch.setattr(
        "buzz.gmail_priority.get_message_caller_id", lambda service, mid: "416 555-1234"
    )
    assert backfill_caller_ids(str(tmp_path), object()) == (1, 0, 0)
    assert path.stat().st_mtime_ns == mtime
    assert index.search("", "", "")[0].caller_id == "416 555-1234"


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

    assert client.get("/").status_code == 302
    client = _logged_in(app)

    response = client.get(
        "/api/transcripts?phone=6133771287"
    )
    assert response.status_code == 200
    assert len(response.get_json()) == 1

    response = client.get(
        "/api/transcripts?phone=5551234567"
    )
    assert response.status_code == 200
    assert response.get_json() == []


def test_web_app_filters_by_gmail_id_and_clears_search(tmp_path):
    (tmp_path / "matching.txt").write_text(
        "Voicemail date: December 11, 2026\n"
        "Gmail message ID: ABCDEF123456\n\nTranscript:\nMatching message.",
        encoding="utf-8",
    )
    (tmp_path / "other.txt").write_text(
        "Voicemail date: December 11, 2026\n"
        "Gmail message ID: 987654FEDCBA\n\nTranscript:\n"
        "Other message. Reference ABCDEF12 appears in this transcript.",
        encoding="utf-8",
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    response = client.get(
        "/?date=2026-12-11&month=2026-12&gmail_id=abcdef12"
    )
    assert response.status_code == 200
    assert b"Matching message." in response.data
    assert b"Other message." not in response.data
    assert b'name="gmail_id" value="abcdef12"' in response.data
    assert b"2026-12-11, 1 transcripts" in response.data
    assert b'<a class="clear-search" href="/">Clear search</a>' in response.data

    api_response = client.get("/api/transcripts?gmail_id=abcdef12")
    assert api_response.status_code == 200
    assert [record["gmail_message_id"] for record in api_response.get_json()] == [
        "ABCDEF123456"
    ]


@pytest.mark.parametrize("date", ["2000-01-15", "undated"])
def test_clear_search_returns_calendar_to_today(tmp_path, date):
    today = datetime.date.today()
    (tmp_path / "today.txt").write_text(
        f"Email date: {today.isoformat()} 12:00:00-05:00\n\n"
        "Transcript:\nCurrent message.",
        encoding="utf-8",
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    search_page = client.get(
        f"/?date={date}&month=2000-01&q=missing&phone=123&gmail_id=abc&sort=oldest"
    )
    clear_url = search_page.data.split(b'<a class="clear-search" href="', 1)[1].split(
        b'"', 1
    )[0]
    response = client.get(clear_url.decode())

    assert response.status_code == 200
    assert f"Messages for {today.isoformat()}".encode() in response.data
    assert today.strftime("%B %Y").encode() in response.data
    today_link = response.data.split(
        f'aria-label="{today.isoformat()}, 1 transcripts"'.encode(), 1
    )[1].split(b">", 1)[0]
    assert b'aria-current="date"' in today_link
    assert b"Current message." in response.data
    assert b'name="q" value=""' in response.data
    assert b'name="phone" value=""' in response.data
    assert b'name="gmail_id" value=""' in response.data
    assert b'value="newest" selected' in response.data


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
    client = _logged_in(app)

    response = client.get(
        f"/transcript/{record.record_id}"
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
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    for path in ("/?date=2026-12-11", f"/transcript/{record.record_id}"):
        response = client.get(path)
        assert response.status_code == 200
        assert b"Extracted date" not in response.data
        assert b"Extracted time" not in response.data
        assert b"January 21st" not in response.data
        assert b"7:42 p.m." not in response.data
        assert b"416-555-0123" in response.data
        assert b"2026-12-11 10:30:00-05:00" not in response.data

    data = client.get("/api/transcripts").get_json()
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
    client = _logged_in(app)

    response = client.get(
        f"/transcript/{record.record_id}"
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
    client = _logged_in(app)

    response = client.get("/?date=undated")

    assert response.status_code == 200
    assert b"Gmail message ID" in response.data
    assert b"1a2752b0d775f8e9" in response.data


def test_web_app_plays_original_gmail_attachment(tmp_path, monkeypatch):
    message_id = "1a2752b0d775f8e9"
    transcript_path = tmp_path / "voicemail (transcribed on 16-Dec-2026 14-37-00).txt"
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
    client = _logged_in(app)
    url = f"/transcript/{record.record_id}/attachment"

    assert app.test_client().get(url).status_code == 302
    for page in ("/?date=undated", f"/transcript/{record.record_id}"):
        page_data = client.get(page).data
        assert url.encode() in page_data
        assert b'Download to play' in page_data
        assert b'<audio controls preload="none"' in page_data
    row = client.get("/?date=undated&q=voicemail").data.split(
        b'<div class="metadata-table">', 1
    )[1].split(b"</tr>", 1)[0]
    cells = [cell.split(b"</td>", 1)[0] for cell in row.split(b"<td>")[1:]]
    assert b'aria-label="View transcript details"' in cells[-1]
    assert b"<svg" in cells[-1]
    assert f"/transcript/{record.record_id}?".encode() in cells[-1]
    assert b"q=voicemail" in cells[-1]
    assert b'<audio controls preload="none"' in cells[0]
    assert url.encode() in cells[0]
    assert record.filename.encode() not in row
    response = client.get(url)

    assert response.status_code == 200
    assert response.data == b"original audio"
    assert 'inline; filename=voicemail.mp3' in response.headers["Content-Disposition"]
    assert response.mimetype == "audio/mpeg"
    assert response.headers["Cache-Control"] == "no-store"
    assert requests == [(service, message_id, "voicemail.mp3")]
    response = client.get(url, headers={"Range": "bytes=0-7"})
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
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    page_data = client.get("/?date=undated").data
    assert b"Download to play" not in page_data
    row = page_data.split(b'<div class="metadata-table">', 1)[1].split(b"</tr>", 1)[0]
    cells = [cell.split(b"</td>", 1)[0] for cell in row.split(b"<td>")[1:]]
    assert b'aria-label="View transcript details"' in cells[-1]
    assert not cells[0].strip()
    response = client.get(
        f"/transcript/{record.record_id}/attachment"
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
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    monkeypatch.setattr("buzz.webapp.create_gmail_service", lambda **kwargs: object())
    monkeypatch.setattr(
        "buzz.webapp.get_message_attachment", lambda *args: None
    )
    url = f"/transcript/{record.record_id}/attachment"
    assert client.get(url).status_code == 404

    def fail(*args):
        raise GmailError("Gmail unavailable")

    monkeypatch.setattr("buzz.webapp.get_message_attachment", fail)
    response = client.get(url)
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
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    response = client.get("/")
    assert response.status_code == 200
    assert today.isoformat().encode() in response.data
    assert b'<main class="workspace">' in response.data
    assert b'<html lang="en" data-theme="dark">' in response.data
    assert b'>Settings</a>' in response.data
    assert b"buzz-web-theme" in response.data
    assert b'"calendar messages"\n        "search messages"\n        "reprocess messages"' in response.data
    assert b"gap: .55rem 1.35rem;" in response.data
    assert b"overflow-y: auto;" in response.data
    assert b".transcript:nth-child(even) { background: #e5efef; }" in response.data
    assert b'html[data-theme="dark"] .transcript:nth-child(even)' in response.data
    assert b'aria-label="Transcript calendar"' in response.data
    assert b'aria-label="Messages"' in response.data
    assert b'aria-label="Optometry eye logo"' in response.data
    assert b'aria-label="Eyeglasses illustration"' in response.data
    assert b'aria-label="Eye chart illustration"' in response.data
    assert b'<form class="search-panel panel"' in response.data
    assert b'<details class="reprocess-panel">' in response.data
    assert b'data-record-id="' in response.data
    assert b'id="new-message-notice"' in response.data
    assert b'new EventSource("/api/message-events")' in response.data
    assert b'window.setInterval(checkForNewMessages, 30000)' not in response.data
    assert b"if (!playing)" not in response.data
    assert b">Search</button>" in response.data
    assert b"Search selected day" not in response.data
    assert b"First today" in response.data
    assert b"Second today" in response.data
    assert b"Yesterday only" not in response.data
    assert response.data.count(b"<article>") == 1

    response = client.get(f"/?date={yesterday.isoformat()}")
    assert b"Yesterday only" in response.data
    assert b"First today" not in response.data
    assert b"Second today" not in response.data


@pytest.mark.parametrize("query", [
    "date=2026-11-05",
    "date=2026-11-05&q=refill",
    "date=2026-11-05&caller=4165550101",
    "date_from=2026-11-05&date_to=2026-11-06",
    "date=2026-11-05&phone=4165550101",
])
def test_message_ids_match_filtered_page_without_rendering_it(tmp_path, monkeypatch, query):
    for name, date, caller, text in (
        ("one", "November 05, 2026", "4165550101", "Refill."),
        ("two", "November 05, 2026", "4165550102", "Other."),
        ("three", "November 06, 2026", "4165550101", "Refill tomorrow."),
    ):
        (tmp_path / f"{name}.txt").write_text(
            f"Voicemail date: {date}\nCaller ID: {caller}\n\nTranscript:\n{text}",
            encoding="utf-8",
        )
    app = create_app(str(tmp_path), "admin", "secret")
    assert app.test_client().get("/api/message-ids").status_code == 401
    client = _logged_in(app)
    page = client.get(f"/?{query}").get_data(as_text=True)
    expected = set(re.findall(
        r'<section class="transcript[^"]*"[^>]*data-record-id="([^"]+)"', page,
    ))
    monkeypatch.setattr(
        webapp, "render_template",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("rendered a page")),
    )
    monkeypatch.setattr(
        webapp.TranscriptIndex, "_records",
        lambda *args: (_ for _ in ()).throw(AssertionError("loaded full transcript records")),
    )
    response = client.get(f"/api/message-ids?{query}")
    assert response.status_code == 200
    assert set(response.json) == expected


def test_settings_page_is_protected_and_preserves_calendar_context(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = app.test_client()
    response = client.get("/settings")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")

    client = _logged_in(app)
    response = client.get(
        "/settings?date=2026-02-13&month=2026-02&q=eye&phone=555&sort=oldest"
    )
    assert response.status_code == 200
    assert b'<title>Settings - Buzz transcripts</title>' in response.data
    assert (
        b'href="/?date=2026-02-13&amp;month=2026-02&amp;q=eye&amp;phone=555&amp;sort=oldest"'
        in response.data
    )
    assert b'name="theme" value="dark"' in response.data
    assert b'name="theme" value="light"' in response.data
    assert b">Save appearance</button>" in response.data
    assert b"buzz-web-theme" in response.data


def test_settings_displays_app_version(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "VERSION", "9.8.7-test")
    monkeypatch.setattr(webapp, "get_build_version", lambda: "42.2 (run 987)")
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    response = client.get("/settings")

    assert response.status_code == 200
    assert b"Buzz version: 9.8.7-test" in response.data
    assert b"Build: 42.2 (run 987)" in response.data


def test_settings_saves_defaults_and_displays_recorded_backup_locations(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    page = client.get("/settings?date=2026-02-13").get_data(as_text=True)
    assert str(tmp_path) in page
    assert page.count("Not recorded") == 3
    assert client.post("/settings/backup-paths", data={}).status_code == 400
    token = webapp._action_token(app, "global", "backup-paths")
    assert client.post("/settings/backup-paths", data={
        "csrf_token": token, "backup_folder": "relative", "restore_folder": "",
    }).status_code == 400
    backup_folder = tmp_path / "backup & archive"
    restore_folder = tmp_path / "restored"
    response = client.post("/settings/backup-paths?date=2026-02-13", data={
        "csrf_token": token, "backup_folder": str(backup_folder),
        "restore_folder": str(restore_folder),
    }, follow_redirects=True)
    assert response.status_code == 200
    assert html.escape(str(backup_folder)) in response.get_data(as_text=True)
    assert str(restore_folder) in response.get_data(as_text=True)
    assert "date=2026-02-13" in response.get_data(as_text=True)
    locations = BackupLocations()
    locations.record_backup(backup_folder / "first.zip")
    locations.record_restore(backup_folder / "old.zip", restore_folder)
    restarted = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = restarted.get("/settings").get_data(as_text=True)
    assert html.escape(str(backup_folder / "first.zip")) in page
    assert html.escape(str(backup_folder / "old.zip")) in page
    assert str(restore_folder) in page
    assert "Not recorded" not in page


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
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    response = client.get(
        "/?date=2028-02-29&q=match&sort=oldest"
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
        "/?date=2028-02-29&month=2028-03&q=match"
    )
    assert b"March 2028" in response.data
    assert b"First match." in response.data
    assert b"Other day match." not in response.data

    response = client.get("/?date=2028-02-28")
    assert b"No transcripts match this day and these filters." in response.data

    response = client.get("/?date=undated")
    assert b"Transcript without date." in response.data
    assert b"First match." not in response.data


@pytest.mark.parametrize(
    "search", ["q=unique", "phone=4165551234", "gmail_id=abcdef"]
)
def test_search_selects_latest_matching_day_and_preserves_navigation(tmp_path, search):
    for filename, day, text in (
        ("old.txt", "November 30, 2026", "Older unique message."),
        ("new.txt", "January 12, 2027", "Latest unique message."),
    ):
        (tmp_path / filename).write_text(
            f"Voicemail date: {day}\n"
            "Extracted phone: 416-555-1234\n"
            f"Gmail message ID: ABCDEF{filename}\n\nTranscript:\n{text}",
            encoding="utf-8",
        )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    response = client.get(
        f"/?date=2026-12-01&month=2026-12&find_latest=1&{search}",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"January 2027" in response.data
    assert b"Latest unique message." in response.data
    if search.startswith("phone="):
        assert b"Phone search: 4165551234 (all dates)" in response.data
        assert b"Older unique message." in response.data
    else:
        assert b"Messages for 2027-01-12" in response.data
        assert b"Older unique message." not in response.data
    assert b'name="find_latest" value="1"' in response.data

    phone_day = "&phone_day=1" if search.startswith("phone=") else ""
    response = client.get(f"/?date=2026-11-30&month=2026-11&{search}{phone_day}")
    assert b"Messages for 2026-11-30" in response.data
    assert b"Older unique message." in response.data
    assert b"Latest unique message." not in response.data


def test_search_without_dated_matches_preserves_or_shows_undated(tmp_path):
    (tmp_path / "undated.txt").write_text(
        "Transcript without date.", encoding="utf-8"
    )
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))

    response = client.get(
        "/?date=2026-12-01&month=2026-12&find_latest=1&q=missing",
        follow_redirects=True,
    )
    assert b"Messages for 2026-12-01" in response.data
    assert b"No transcripts match this day and these filters." in response.data

    response = client.get(
        "/?date=2026-12-01&month=2026-12&find_latest=1&q=without",
        follow_redirects=True,
    )
    assert b"Undated messages" in response.data
    assert b"Transcript without date." in response.data

    response = client.get(
        "/?date=2026-12-01&month=2026-12&find_latest=1",
        follow_redirects=True,
    )
    assert b"Messages for 2026-12-01" in response.data


@pytest.mark.parametrize(
    "query", ["date=2028-02-30", "date=20280229", "month=2028-13", "month=2028-2"]
)
def test_calendar_rejects_invalid_date_or_month(tmp_path, query):
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    assert client.get(f"/?{query}").status_code == 400


def test_calendar_context_survives_detail_and_delete(tmp_path):
    transcript_path = tmp_path / "voicemail.txt"
    transcript_path.write_text(
        "Email date: 2028-02-29 10:00:00-05:00\n\nTranscript:\nA message.",
        encoding="utf-8",
    )
    record = parse_transcript(transcript_path)
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
    context = "date=2028-02-29&month=2028-02&q=message&sort=oldest"
    detail = client.get(
        f"/transcript/{record.record_id}?{context}"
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
    client = _logged_in(app)

    response = client.get(
        "/api/transcripts?phone=6472005706"
    )

    assert response.status_code == 200
    assert len(response.get_json()) == 1


def test_web_displays_and_searches_caller_id_and_transcribed_phone(tmp_path):
    path = tmp_path / "voicemail.txt"
    path.write_text(
        "Caller ID: 416 555-1234\nExtracted phone: 647-555-9876\n\n"
        "Transcript:\nPlease call 647-555-9876.",
        encoding="utf-8",
    )
    record = parse_transcript(path)
    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    for url in ("/?date=undated", f"/transcript/{record.record_id}"):
        page = client.get(url).data
        row = page.split(b'<div class="metadata-table">', 1)[1]
        assert b"<strong>CallerID:</strong> 416 555-1234<br>" in row
        assert b"<strong>Phone:</strong> 647-555-9876" in row
    for phone in ("4165551234", "6475559876"):
        matches = client.get(f"/api/transcripts?phone={phone}").get_json()
        assert len(matches) == 1
        assert matches[0]["caller_id"] == "416 555-1234"
        assert matches[0]["extracted_phone"] == "647-555-9876"
    assert client.get("/api/transcripts?phone=1234647").get_json() == []


def test_phone_search_matches_txt_filename(tmp_path):
    (tmp_path / "647-200-5706 Voice File.txt").write_text(
        "Extracted phone: not detected\n\n"
        "Transcript:\n"
        "A voicemail transcript.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)

    response = client.get(
        "/api/transcripts?phone=6472005706"
    )

    assert response.status_code == 200
    assert len(response.get_json()) == 1


def test_phone_search_ignores_gmail_id_and_source_directories(tmp_path):
    gmail_id = "1a9876a5ff5a0fba"
    (tmp_path / f"{gmail_id[:12]}-416-555-0123 Voice File.txt").write_text(
        f"Gmail message ID: {gmail_id}\n"
        f"Source file: C:\\Temp\\9876\\{gmail_id[:12]}-416-555-0123 Voice File.mp3\n"
        "Caller ID: 416-555-0123\nExtracted phone: not detected\n\n"
        "Transcript:\nUnrelated Gmail message.",
        encoding="utf-8",
    )
    (tmp_path / "linked.txt").write_text(
        "Caller ID: 416-555-0123\n\nTranscript:\nLinked unrelated message.",
        encoding="utf-8",
    )
    (tmp_path / "genuine.txt").write_text(
        "Source file: C:\\Temp\\647-555-9876 Voice File.mp3\n\n"
        "Transcript:\nGenuine message.",
        encoding="utf-8",
    )
    index = webapp.TranscriptIndex(str(tmp_path))
    index.search("", "", "")
    with sqlite3.connect(index.path) as db:
        db.execute(
            "UPDATE transcripts SET filename_phone = ?, source_phone = ? "
            "WHERE json_extract(data, '$.gmail_message_id') = ?",
            ("19876554165550123", "987619876554165550123", gmail_id),
        )

    client = _logged_in(create_app(str(tmp_path), "admin", "secret"))
    page = client.get("/?phone=9876").get_data(as_text=True)
    assert "Genuine message." in page
    assert "Unrelated Gmail message." not in page
    assert "Linked unrelated message." not in page
    assert [item["filename"] for item in client.get(
        "/api/transcripts?phone=9876"
    ).get_json()] == ["genuine.txt"]

    matches = client.get("/api/transcripts?phone=0123").get_json()
    assert {item["filename"] for item in matches} == {
        f"{gmail_id[:12]}-416-555-0123 Voice File.txt", "linked.txt"
    }


def test_phone_search_does_not_cross_field_boundaries(tmp_path):
    (tmp_path / "289-264-7564 Voice File.txt").write_text(
        "Source file: C:\\Temp\\289-264-7564 Voice File.mp3\n"
        "Extracted phone: not detected\n\n"
        "Transcript:\n"
        "January the 21st at 10 a.m.",
        encoding="utf-8",
    )
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)

    response = client.get(
        "/api/transcripts?phone=4321"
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
    client = _logged_in(app)

    newest = client.get(
        "/api/transcripts?sort=newest"
    )
    oldest = client.get(
        "/api/transcripts?sort=oldest"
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
    client = _logged_in(app)

    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()
    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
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
    client = _logged_in(app)

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": "invalid", "confirm": "DELETE"},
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
    client = _logged_in(app)
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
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
    client = _logged_in(app)
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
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
    client = _logged_in(app)
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"delete:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/delete",
        data={"delete_token": token, "confirm": "DELETE"},
    )

    assert response.status_code == 302
    assert not transcript_path.exists()
    assert not source_path.exists()


def test_web_app_health_endpoint(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)

    response = client.get("/health")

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
    client = _logged_in(app)
    token = hmac.new(
        app.config["DELETE_SECRET"],
        f"reprocess:{record.record_id}".encode("utf-8"),
        digestmod="sha256",
    ).hexdigest()

    response = client.post(
        f"/transcript/{record.record_id}/reprocess",
        data={"reprocess_token": token, "confirm": "REPROCESS"},
    )

    assert response.status_code == 302
    request_files = list(
        (tmp_path / ".gmail-reprocess-requests").glob("*.json")
    )
    assert len(request_files) == 1


def test_web_app_queues_global_gmail_reprocessing(tmp_path):
    app = create_app(str(tmp_path), "admin", "secret")
    client = _logged_in(app)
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
    )

    assert response.status_code == 302
    request_files = list(
        (tmp_path / ".gmail-reprocess-requests").glob("*.json")
    )
    assert len(request_files) == 1
