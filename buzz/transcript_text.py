import re
from collections.abc import Iterator
from pathlib import Path


REPROCESS_STAGING_PREFIX = ".buzz-gmail-reprocess-"
METADATA_TABLE_HEADERS = (
    "Voicemail date",
    "Voicemail time",
    "Extracted phone",
    "Received date",
    "Gmail message ID",
)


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
        lines = metadata_text.splitlines()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("|") and stripped.endswith("|"):
                if index + 2 < len(lines):
                    headers = _markdown_table_cells(lines[index])
                    separator_cells = _markdown_table_cells(lines[index + 1])
                    values = _markdown_table_cells(lines[index + 2])
                    if (
                        headers == list(METADATA_TABLE_HEADERS)
                        and len(separator_cells) == len(headers)
                        and all(
                            cell and set(cell) <= {"-", ":"}
                            for cell in separator_cells
                        )
                        and len(values) == len(headers)
                    ):
                        metadata.update(zip(headers, values))
                continue
            key, separator, value = line.partition(":")
            if separator:
                metadata[key.strip()] = value.strip()
    return metadata, transcript


def _markdown_table_cells(line: str) -> list[str]:
    return [
        cell.strip().replace("\\|", "|")
        for cell in re.split(r"(?<!\\)\|", line.strip()[1:-1])
    ]
