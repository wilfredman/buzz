import json
import os
import sqlite3
import struct
import zipfile

import pytest

from buzz import backup as backup_module
from buzz.backup import create_backup, restore_backup


def test_backup_and_restore_preserve_files_hidden_state_and_timestamps(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("Transcript: hello", encoding="utf-8")
    (source / ".buzz-call-history.sqlite3").write_bytes(b"cdr database")
    (source / ".buzz-followup.sqlite3").write_bytes(b"follow-up database")
    (source / ".gmail-history.json").write_text('{"history": 1}', encoding="utf-8")
    (source / ".gmail-history.jobs.sqlite3").write_bytes(b"queue database")
    requests = source / ".gmail-reprocess-requests"
    requests.mkdir()
    (requests / "request.json").write_text("{}", encoding="utf-8")
    (source / "empty").mkdir()
    timestamp = 1_700_000_000_123_456_700
    os.utime(source / "message.txt", ns=(timestamp, timestamp))
    archive = tmp_path / "backup.zip"

    create_backup(source, archive)
    target = tmp_path / "restored"
    target.mkdir()
    restore_backup(archive, target)

    for path in source.rglob("*"):
        restored = target / path.relative_to(source)
        assert restored.is_dir() if path.is_dir() else restored.read_bytes() == path.read_bytes()
    assert (target / "message.txt").stat().st_mtime_ns == (
        source / "message.txt"
    ).stat().st_mtime_ns


def test_backup_refuses_overwrite_or_destination_inside_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("original", encoding="utf-8")
    archive = tmp_path / "existing.zip"
    archive.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        create_backup(source, archive)
    assert archive.read_bytes() == b"existing"
    with pytest.raises(ValueError, match="outside"):
        create_backup(source, source / "backup.zip")
    assert not (source / "backup.zip").exists()


def test_backup_replaces_existing_archive_only_after_success(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("new backup", encoding="utf-8")
    archive = tmp_path / "existing.zip"
    archive.write_bytes(b"old backup")
    monkeypatch.setattr(backup_module, "MAX_MANIFEST_SIZE", 1)

    with pytest.raises(ValueError, match="Too many"):
        create_backup(source, archive, overwrite=True)
    assert archive.read_bytes() == b"old backup"

    monkeypatch.undo()
    create_backup(source, archive, overwrite=True)
    restored = tmp_path / "restored"
    restore_backup(archive, restored)
    assert (restored / "message.txt").read_text(encoding="utf-8") == "new backup"


def test_backup_does_not_replace_archive_changed_during_backup(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("message", encoding="utf-8")
    archive = tmp_path / "existing.zip"
    archive.write_bytes(b"old backup")
    original_write = zipfile.ZipFile.write

    def replace_archive(backup, *args, **kwargs):
        original_write(backup, *args, **kwargs)
        archive.write_bytes(b"changed backup")

    monkeypatch.setattr(zipfile.ZipFile, "write", replace_archive)
    with pytest.raises(ValueError, match="changed during backup"):
        create_backup(source, archive, overwrite=True)
    assert archive.read_bytes() == b"changed backup"


def test_restore_refuses_nonempty_folder_without_changing_it(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("backup", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    create_backup(source, archive)
    target = tmp_path / "target"
    target.mkdir()
    (target / "message.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        restore_backup(archive, target)
    assert (target / "message.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("name", ["../escape.txt", "C:/escape.txt", "sub\\escape.txt"])
def test_restore_rejects_unsafe_archive_paths(tmp_path, name):
    archive = tmp_path / "invalid.zip"
    with zipfile.ZipFile(archive, "w") as backup:
        backup.writestr("manifest.json", json.dumps({
            "version": 1,
            "directories": [],
            "files": [{"path": name, "size": 1, "mtime_ns": 1, "entry": "files/0"}],
        }))
        backup.writestr("files/0", "x")
    target = tmp_path / "target"
    with pytest.raises(ValueError, match="path"):
        restore_backup(archive, target)
    assert not target.exists()
    assert not (tmp_path / "escape.txt").exists()


def test_restore_rejects_corrupted_archive(tmp_path):
    archive = tmp_path / "invalid.zip"
    archive.write_bytes(b"not a zip file")
    with pytest.raises(zipfile.BadZipFile):
        restore_backup(archive, tmp_path / "target")
    assert not (tmp_path / "target").exists()


def test_restore_rejects_corrupted_file_without_touching_destination(tmp_path):
    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as backup:
        backup.writestr("files/0", "message")
        backup.writestr("manifest.json", json.dumps({
            "version": 1, "directories": [],
            "files": [{"path": "message.txt", "size": 7, "mtime_ns": 1, "entry": "files/0"}],
        }))
    with zipfile.ZipFile(archive) as backup:
        offset = backup.getinfo("files/0").header_offset
    with archive.open("r+b") as output:
        output.seek(offset + 26)
        name_length, extra_length = struct.unpack("<HH", output.read(4))
        output.seek(offset + 30 + name_length + extra_length)
        byte = output.read(1)
        output.seek(-1, os.SEEK_CUR)
        output.write(bytes([byte[0] ^ 1]))
    target = tmp_path / "target"
    target.mkdir()
    with pytest.raises((zipfile.BadZipFile, backup_module.zlib.error)):
        restore_backup(archive, target)
    assert target.is_dir()
    assert list(target.iterdir()) == []


def test_backup_removes_incomplete_archive_when_source_changes(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("original", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    signature = backup_module._signature
    calls = 0

    def changing_signature(path):
        nonlocal calls
        calls += 1
        value = signature(path)
        return value if calls == 1 else (*value[:-1], value[-1] + 1)

    monkeypatch.setattr(backup_module, "_signature", changing_signature)
    with pytest.raises(ValueError, match="changed during backup"):
        create_backup(source, archive)
    assert not archive.exists()


def test_backup_command_refuses_running_supervisor(tmp_path, monkeypatch):
    from PyQt6.QtCore import QLockFile

    monkeypatch.setattr(backup_module, "user_data_dir", lambda name: str(tmp_path))
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("message", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    create_backup(source, archive)
    lock = QLockFile(str(tmp_path / "service-supervisor.lock"))
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    try:
        assert backup_module.run_backup([
            "restore", "--directory", str(tmp_path / "restored"),
            "--archive", str(archive),
        ]) == 1
    finally:
        lock.unlock()
    assert not (tmp_path / "restored").exists()
    assert backup_module.run_backup([
        "restore", "--directory", str(tmp_path / "restored"), "--archive", str(archive),
    ]) == 0
    assert (tmp_path / "restored" / "message.txt").read_text(encoding="utf-8") == "message"
    locations = backup_module.BackupLocations().read()
    assert locations.last_restore_archive == str(archive)
    assert locations.last_restore_folder == str(tmp_path / "restored")


def test_restore_reports_location_write_failure_without_claiming_restore_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_module, "user_data_dir", lambda name: str(tmp_path))
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("message", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    create_backup(source, archive)

    def fail(*args):
        raise sqlite3.OperationalError("settings database unavailable")

    monkeypatch.setattr(backup_module.BackupLocations, "record_restore", fail)
    result = backup_module.run_backup([
        "restore", "--directory", str(tmp_path / "restored"), "--archive", str(archive),
    ])
    assert result == 2
    assert (tmp_path / "restored" / "message.txt").read_text(encoding="utf-8") == "message"


def test_backup_rejects_an_oversized_manifest_without_leaving_archive(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "message.txt").write_text("message", encoding="utf-8")
    archive = tmp_path / "backup.zip"
    monkeypatch.setattr(backup_module, "MAX_MANIFEST_SIZE", 1)
    with pytest.raises(ValueError, match="Too many"):
        create_backup(source, archive)
    assert not archive.exists()
