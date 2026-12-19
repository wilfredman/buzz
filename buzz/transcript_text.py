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
_PHONE_PATTERNS = (
    r"(?<!\d)(?:\+\d{1,3}[\s,.:-]+)?(?:\(\d{2,4}\)|\d{2,4})[\s,.:-]+\d{3,4}[\s,.:-]+\d{4}\b",
    r"(?<!\w)(?:\+?1[ .-]?)?\d{10}(?!\w)",
    r"(?<!\d)(?:\+?1[\s.-]+)?(?:\(\d{3}\)|\d{3})[\s,?.:-]+(?:\d[\s,?.:-]+){3}\d{4}(?!\d)",
)
_NAME_TOKEN = re.compile(r"[^\W\d_][\w'’-]*", re.UNICODE)
_NAME_STOP_WORDS = {
    "a", "about", "am", "an", "and", "at", "because", "but", "call", "calling",
    "can", "doctor", "dr", "for", "from", "has", "have", "he", "here", "i", "is",
    "mr", "mrs", "ms", "my", "needs", "or", "our", "please", "regarding", "she",
    "speaking", "that", "the", "they", "this", "to", "was", "we", "which", "who",
    "with", "would",
}
_CALLER_NAME_PATTERNS = (
    re.compile(
        r"\b(?:my\s+name\s+is|caller(?:'s)?\s+name\s*(?:is|:)|caller\s*:)"
        r"\s*([^,.;!?\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:this\s+is|i\s+am|i['’]m|it['’]s)\s*([^,.;!?\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:the\s+)?message\s+is\s+from\s+([^,.;!?\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:(?:oh\s+)?(?:hi|hello|hey)|good\s+(?:morning|afternoon|evening))"
        r"\s*,?\s+(?:(?:mr|mrs|ms|miss|dr)\.?\s+)?"
        r"([^,.;!?\n]+?)\s*,?\s+calling\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*((?:[A-Z][\w'’-]*\s+){1,2}[A-Z][\w'’-]*)\s*,?\s*"
        r"(?=(?:\+?1[\s().-]*)?(?:\d[\s().-]*){10,})"
    ),
)
_PATIENT_NAME_PATTERNS = (
    re.compile(
        r"\bpatient(?:'s)?\s+name\s*(?:is|:)\s*([^,.;!?\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bpatient\s+(?:is|:)\s*([^,.;!?\n]+)",
        re.IGNORECASE,
    ),
)
_RELATIONSHIP_TERMS = (
    r"(?:daughter|son|wife|husband|mother|father|mom|dad|parent|sister|brother|"
    r"child|spouse|partner|aunt|uncle|cousin|grandmother|grandfather|grandma|"
    r"grandpa|niece|nephew|granddaughter|grandson|stepdaughter|stepson|"
    r"stepmother|stepfather|stepmom|stepdad|friend|caregiver|guardian|neighbor|"
    r"neighbour|colleague|coworker|assistant|girlfriend|boyfriend|fiance|"
    r"fiancée|relative|family\s+member|significant\s+other)"
)
_RELATED_NAME_PATTERNS = (
    re.compile(
        rf"\bmy\s+{_RELATIONSHIP_TERMS}(?:['’]s)?\s+name\s*(?:is|:)\s*"
        r"([^,.;!?\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bmy\s+{_RELATIONSHIP_TERMS}(?:['’]s)?\b.{{0,180}}?"
        r"\b(?:her|his|their)\s+name\s*(?:is|:)\s*([^,.;!?\n]+)",
        re.IGNORECASE | re.DOTALL,
    ),
)


def transcript_paths(root: Path) -> Iterator[Path]:
    for path in root.rglob("*.txt"):
        if not any(
            part.startswith(REPROCESS_STAGING_PREFIX)
            for part in path.relative_to(root).parts[:-1]
        ):
            yield path


def extract_phone_number(text: str) -> str:
    for pattern in _PHONE_PATTERNS:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return match.group(0).strip()
    return ""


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


def extract_voicemail_names(transcript: str) -> tuple[str, str, str]:
    def extract(patterns: tuple[re.Pattern[str], ...], check_capitalization: bool = False) -> str:
        for pattern in patterns:
            for match in pattern.finditer(transcript):
                names = []
                for token in _NAME_TOKEN.findall(match.group(1)):
                    if token.casefold() in _NAME_STOP_WORDS:
                        break
                    names.append(token)
                    if len(names) == 3:
                        break
                if names and (
                    not check_capitalization or names[0][0].isupper()
                ):
                    return " ".join(names)
        return ""

    caller_name = extract(_CALLER_NAME_PATTERNS[:1]) or extract(
        _CALLER_NAME_PATTERNS[1:], check_capitalization=True
    )
    patient_name = extract(_PATIENT_NAME_PATTERNS[:1]) or extract(
        _PATIENT_NAME_PATTERNS[1:], check_capitalization=True
    )
    related_name = extract(_RELATED_NAME_PATTERNS, check_capitalization=True)
    return caller_name, patient_name, related_name


def _markdown_table_cells(line: str) -> list[str]:
    return [
        cell.strip().replace("\\|", "|")
        for cell in re.split(r"(?<!\\)\|", line.strip()[1:-1])
    ]
