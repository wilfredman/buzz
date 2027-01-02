import argparse
import json
import logging
import ntpath
import os
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from platformdirs import user_data_dir

MAX_MANIFEST_SIZE = 16 * 1024 * 1024


@dataclass(frozen=True)
class BackupPaths:
    backup_folder: str = ""
    restore_folder: str = ""
    last_backup: str = ""
    last_restore_archive: str = ""
    last_restore_folder: str = ""


class BackupLocations:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else Path(user_data_dir("Buzz")) / "backup-paths.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS paths (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.commit()
        except sqlite3.Error:
            db.close()
            raise
        return db

    def read(self) -> BackupPaths:
        with closing(self._connect()) as db:
            values = dict(db.execute("SELECT key, value FROM paths"))
        return BackupPaths(
            backup_folder=values.get("backup_folder", ""),
            restore_folder=values.get("restore_folder", ""),
            last_backup=values.get("last_backup", ""),
            last_restore_archive=values.get("last_restore_archive", ""),
            last_restore_folder=values.get("last_restore_folder", ""),
        )

    def _write(self, values: dict[str, str]) -> None:
        with closing(self._connect()) as db, db:
            db.executemany(
                "INSERT INTO paths (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                values.items(),
            )

    def set_defaults(self, backup_folder: str, restore_folder: str) -> None:
        backup_folder = backup_folder.strip()
        restore_folder = restore_folder.strip()
        for label, value in (("Backup", backup_folder), ("Restore", restore_folder)):
            if value and (
                len(value) > 4096 or any(char in value for char in "\0\r\n")
                or not Path(value).is_absolute()
            ):
                raise ValueError(f"{label} folder must be an absolute path.")
        self._write({"backup_folder": backup_folder, "restore_folder": restore_folder})

    def record_backup(self, archive: Path) -> None:
        self._write({"last_backup": os.path.abspath(archive)})

    def record_restore(self, archive: Path, folder: Path) -> None:
        self._write({
            "last_restore_archive": os.path.abspath(archive),
            "last_restore_folder": os.path.abspath(folder),
        })


def _relative_path(value: object) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Invalid backup path")
    path = PurePosixPath(value)
    if path.is_absolute() or "/".join(path.parts) != value:
        raise ValueError("Invalid backup path")
    for part in path.parts:
        if (
            part in (".", "..")
            or part.endswith((" ", "."))
            or any(char in part for char in '<>:"|?*\0')
            or ntpath.isreserved(part)
        ):
            raise ValueError("Invalid backup path")
    return Path(*path.parts)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _signature(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _walk_error(error: OSError) -> None:
    raise error


def create_backup(directory: Path, archive: Path, *, overwrite: bool = False) -> None:
    source = directory.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("Transcript folder is not a directory")
    destination = archive.absolute()
    if destination.resolve().is_relative_to(source):
        raise ValueError("Save the backup outside the transcript folder")

    if overwrite:
        if _is_link(destination) or not destination.is_file():
            raise ValueError("Backup destination must be an existing regular file")
        original = _signature(destination)
        with tempfile.TemporaryDirectory(prefix=".buzz-backup-", dir=destination.parent) as temp:
            staged = Path(temp) / "backup.zip"
            create_backup(source, staged)
            if _is_link(destination) or not destination.is_file() or _signature(destination) != original:
                raise ValueError("Backup destination changed during backup")
            os.replace(staged, destination)
        return

    directories = []
    files = []
    for root, subdirectories, filenames in os.walk(
        source, followlinks=False, onerror=_walk_error
    ):
        current = Path(root)
        for name in sorted(subdirectories):
            path = current / name
            if _is_link(path):
                raise ValueError(f"Cannot back up a linked directory: {path}")
            relative = path.relative_to(source).as_posix()
            _relative_path(relative)
            directories.append(relative)
        for name in sorted(filenames):
            path = current / name
            if _is_link(path) or not path.is_file():
                raise ValueError(f"Cannot back up a linked or special file: {path}")
            relative = path.relative_to(source).as_posix()
            _relative_path(relative)
            signature = _signature(path)
            files.append((path, relative, signature))

    with destination.open("xb") as output:
        try:
            with zipfile.ZipFile(
                output, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False
            ) as backup:
                entries = []
                for index, (path, relative, signature) in enumerate(files):
                    entry = f"files/{index}"
                    backup.write(path, entry)
                    if _signature(path) != signature:
                        raise ValueError(f"File changed during backup: {path}")
                    entries.append({
                        "path": relative, "size": signature[2],
                        "mtime_ns": signature[3], "entry": entry,
                    })
                for path, _, signature in files:
                    if _signature(path) != signature:
                        raise ValueError(f"File changed during backup: {path}")
                manifest = json.dumps({
                    "version": 1, "directories": directories, "files": entries,
                }, ensure_ascii=False).encode("utf-8")
                if len(manifest) > MAX_MANIFEST_SIZE:
                    raise ValueError("Too many files or paths in the backup")
                backup.writestr("manifest.json", manifest)
        except BaseException:
            output.close()
            destination.unlink()
            raise


def restore_backup(archive: Path, directory: Path) -> None:
    destination = directory.absolute()
    exists = destination.exists()
    if _is_link(destination) or (exists and (
        not destination.is_dir() or any(destination.iterdir())
    )):
        raise ValueError("Restore destination must be an empty folder")
    original = destination.stat() if exists else None
    if not destination.parent.is_dir():
        raise ValueError("Restore destination parent folder does not exist")

    with zipfile.ZipFile(archive) as backup:
        entries = backup.infolist()
        manifests = [entry for entry in entries if entry.filename == "manifest.json"]
        if len(manifests) != 1 or manifests[0].file_size > MAX_MANIFEST_SIZE:
            raise ValueError("Invalid backup manifest")
        try:
            manifest = json.loads(backup.read(manifests[0]))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Invalid backup manifest") from exc
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("version"), int)
            or isinstance(manifest.get("version"), bool)
            or manifest["version"] != 1
            or not isinstance(manifest.get("directories"), list)
            or not isinstance(manifest.get("files"), list)
        ):
            raise ValueError("Invalid backup manifest")

        seen: set[str] = set()
        directories = []
        for name in manifest["directories"]:
            path = _relative_path(name)
            key = path.as_posix().casefold()
            if key in seen:
                raise ValueError("Duplicate backup path")
            seen.add(key)
            directories.append(path)
        files = []
        for index, item in enumerate(manifest["files"]):
            if not isinstance(item, dict):
                raise ValueError("Invalid backup file entry")
            path = _relative_path(item.get("path"))
            key = path.as_posix().casefold()
            if key in seen:
                raise ValueError("Duplicate backup path")
            seen.add(key)
            entry = item.get("entry")
            size = item.get("size")
            mtime = item.get("mtime_ns")
            if (
                entry != f"files/{index}"
                or not isinstance(size, int) or isinstance(size, bool) or size < 0
                or not isinstance(mtime, int) or isinstance(mtime, bool)
            ):
                raise ValueError("Invalid backup file entry")
            files.append((path, entry, size, mtime))
        expected = {"manifest.json", *(entry for _, entry, _, _ in files)}
        if len(entries) != len(expected) or {entry.filename for entry in entries} != expected:
            raise ValueError("Invalid backup contents")
        if any(
            backup.getinfo(entry).is_dir() or backup.getinfo(entry).file_size != size
            for _, entry, size, _ in files
        ):
            raise ValueError("Invalid backup file size")
        if sum(size for _, _, size, _ in files) > shutil.disk_usage(destination.parent).free:
            raise ValueError("Not enough free space to restore the backup")

        with tempfile.TemporaryDirectory(prefix=".buzz-restore-", dir=destination.parent) as temp:
            staged = Path(temp) / "data"
            staged.mkdir()
            for path in directories:
                (staged / path).mkdir(parents=True, exist_ok=True)
            for path, entry, _, mtime in files:
                target = staged / path
                target.parent.mkdir(parents=True, exist_ok=True)
                with backup.open(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                os.utime(target, ns=(mtime, mtime))
            if original is not None:
                current = destination.stat()
                if _is_link(destination) or (
                    current.st_dev, current.st_ino
                ) != (original.st_dev, original.st_ino):
                    raise ValueError("Restore destination changed during restore")
                destination.rmdir()
            elif destination.exists() or _is_link(destination):
                raise ValueError("Restore destination changed during restore")
            staged.rename(destination)


def run_backup(argv: list[str]) -> int:
    from PyQt6.QtCore import QLockFile

    parser = argparse.ArgumentParser(prog="buzz backup")
    parser.add_argument("action", choices=("export", "restore"))
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        lock_dir = Path(user_data_dir("Buzz"))
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(lock_dir / "service-supervisor.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise ValueError("Stop Buzz services before using the backup command")
        try:
            if args.action == "export":
                create_backup(args.directory, args.archive)
            else:
                restore_backup(args.archive, args.directory)
            try:
                locations = BackupLocations(lock_dir / "backup-paths.sqlite3")
                if args.action == "export":
                    locations.record_backup(args.archive)
                else:
                    locations.record_restore(args.archive, args.directory)
            except (OSError, sqlite3.Error):
                logging.exception(
                    "Backup %s completed, but its location could not be saved", args.action
                )
                return 2
        finally:
            lock.unlock()
    except (
        OSError, ValueError, RuntimeError, OverflowError,
        zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error,
    ) as exc:
        logging.exception("Backup %s failed: %s", args.action, exc)
        return 1
    return 0
