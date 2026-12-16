from enum import Enum


class GmailEngine(str, Enum):
    WHISPER = "whisper"
    FASTER_WHISPER = "fasterwhisper"
