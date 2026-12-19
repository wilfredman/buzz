import argparse
import logging
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from buzz.gmail import (
    GmailError, GmailRequestLimiter, create_gmail_service, get_message_caller_id,
    get_message_voicemail_priority,
)
from buzz.transcript_text import parse_transcript_text, transcript_paths


def _replace_transcript(path: Path, temporary: str) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        replace_file = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace_file.argtypes = (
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
            wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID,
        )
        replace_file.restype = wintypes.BOOL
        if not replace_file(str(path), temporary, None, 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(temporary, path)


def _backfill_metadata(
    directory: str, service: Any, label: str, lookup: Callable[[Any, str], str | None]
) -> tuple[int, int, int]:
    root = Path(directory)
    if not root.is_dir():
        raise GmailError(f"Transcript directory does not exist: {directory}")
    values: dict[str, str | None] = {}
    updated = missing = failed = 0
    for path in sorted(transcript_paths(root)):
        try:
            if path.is_symlink():
                raise OSError("Symbolic link transcripts are not supported")
            with path.open(encoding="utf-8", newline="") as file:
                content = file.read()
                original_stat = os.fstat(file.fileno())
            normalized = content.replace("\r\n", "\n")
            metadata, _ = parse_transcript_text(normalized)
            message_id = metadata.get("Gmail message ID", "")
            if metadata.get(label):
                continue
            if not message_id:
                missing += 1
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
                raise ValueError("Invalid Gmail message ID")
            marker = re.search(r"\r?\n\r?\nTranscript:\r?\n", content)
            if marker is None:
                raise ValueError("Transcript metadata section is missing")
            if message_id not in values:
                values[message_id] = lookup(service, message_id)
            value = values[message_id]
            if not value:
                missing += 1
                continue
            newline = "\r\n" if "\r\n" in content else "\n"
            updated_content = (
                content[:marker.start()] + newline + f"{label}: {value}"
                + content[marker.start():]
            )
            descriptor, temporary = tempfile.mkstemp(prefix=".buzz-metadata-", dir=path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
                    file.write(updated_content)
                os.chmod(temporary, stat.S_IMODE(original_stat.st_mode))
                os.utime(temporary, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
                current = path.stat()
                if (current.st_mtime_ns, current.st_size, current.st_ino) != (
                    original_stat.st_mtime_ns, original_stat.st_size, original_stat.st_ino
                ):
                    raise OSError("Transcript changed during metadata backfill")
                _replace_transcript(path, temporary)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            updated += 1
        except (GmailError, OSError, UnicodeError, ValueError) as exc:
            logging.error("Could not backfill %s for %s: %s", label, path, exc)
            failed += 1
    return updated, missing, failed


def backfill_priorities(directory: str, service: Any) -> tuple[int, int, int]:
    return _backfill_metadata(directory, service, "Priority", get_message_voicemail_priority)


def backfill_caller_ids(directory: str, service: Any) -> tuple[int, int, int]:
    return _backfill_metadata(directory, service, "Caller ID", get_message_caller_id)


def _run_backfill(
    argv: list[str], command: str, label: str,
    backfill: Callable[[str, Any], tuple[int, int, int]],
) -> int:
    parser = argparse.ArgumentParser(prog=f"buzz {command}")
    parser.add_argument("--directory", required=True, help="Directory containing TXT transcripts")
    args = parser.parse_args(argv)
    if not Path(args.directory).is_dir():
        parser.error("Transcript directory does not exist")
    try:
        service = create_gmail_service(
            request_limiter=GmailRequestLimiter(threading.Event())
        )
        updated, missing, failed = backfill(args.directory, service)
    except GmailError as exc:
        logging.error("Could not backfill Gmail %s: %s", label, exc)
        return 1
    print(
        f"Updated {updated} transcripts; missing Gmail ID or {label}: {missing}; "
        f"failed: {failed}."
    )
    return 1 if failed else 0


def run_priority_backfill(argv: list[str]) -> int:
    return _run_backfill(argv, "gmail-priority-backfill", "priority", backfill_priorities)


def run_caller_id_backfill(argv: list[str]) -> int:
    return _run_backfill(argv, "gmail-caller-id-backfill", "caller ID", backfill_caller_ids)
