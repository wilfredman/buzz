from collections.abc import Iterator
from pathlib import Path


REPROCESS_STAGING_PREFIX = ".buzz-gmail-reprocess-"


def transcript_paths(root: Path) -> Iterator[Path]:
    for path in root.rglob("*.txt"):
        if not any(
            part.startswith(REPROCESS_STAGING_PREFIX)
            for part in path.relative_to(root).parts[:-1]
        ):
            yield path


def parse_transcript_text(content: str) -> tuple[dict[str, str], str]:
    metadata = {}
    transcript = content
    if "\n\nTranscript:\n" in content:
        metadata_text, transcript = content.split("\n\nTranscript:\n", 1)
        for line in metadata_text.splitlines():
            key, separator, value = line.partition(":")
            if separator:
                metadata[key.strip()] = value.strip()
    return metadata, transcript
