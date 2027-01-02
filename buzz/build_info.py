import argparse
import json
import logging
import os
import sys
from pathlib import Path


BUILD_INFO_FILENAME = "buzz-build.json"
BUILD_FIELDS = {
    "run_number": "GITHUB_RUN_NUMBER",
    "run_id": "GITHUB_RUN_ID",
    "run_attempt": "GITHUB_RUN_ATTEMPT",
}


def _valid_build_info(info: object) -> bool:
    return isinstance(info, dict) and all(
        isinstance(info.get(key), str)
        and info[key].isascii()
        and info[key].isdecimal()
        and int(info[key]) > 0
        for key in BUILD_FIELDS
    )


def write_build_info(directory: Path) -> None:
    info = {key: os.environ.get(variable, "") for key, variable in BUILD_FIELDS.items()}
    if not _valid_build_info(info):
        raise ValueError("GitHub Actions build identifiers are missing or invalid")
    (directory / BUILD_INFO_FILENAME).write_text(json.dumps(info), encoding="utf-8")


def get_build_version() -> str:
    if not getattr(sys, "frozen", False):
        return "Development"
    path = Path(sys.executable).parent / BUILD_INFO_FILENAME
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        if not _valid_build_info(info):
            raise ValueError("Invalid build identifiers")
        return f"{info['run_number']}.{info['run_attempt']} (run {info['run_id']})"
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        logging.warning("Could not read build information from %s", path, exc_info=True)
        return "Unavailable"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Write GitHub Actions build information")
    parser.add_argument("directory", type=Path)
    write_build_info(parser.parse_args().directory)
