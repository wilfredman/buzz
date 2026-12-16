import argparse
import json
import logging
import sys
from pathlib import Path

import keyring.errors

from buzz.store.keyring_store import get_secret, set_secret


SECRET_NAMES = (
    "gmail.oauth.credentials",
    "gmail.oauth.token",
    "gmail.pubsub.service_account",
    "buzz.web.password",
)


def export_credentials(path: Path) -> None:
    secrets = {name: get_secret(name) for name in SECRET_NAMES}
    missing = [name for name, value in secrets.items() if not value]
    if missing:
        raise ValueError(f"Credentials not available: {', '.join(missing)}")
    with path.open("x", encoding="utf-8") as backup:
        json.dump({"version": 1, "secrets": secrets}, backup)


def import_credentials(path: Path) -> None:
    with path.open(encoding="utf-8") as backup:
        data = json.load(backup)
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("secrets"), dict)
    ):
        raise ValueError("Invalid Buzz credential backup")
    secrets = data["secrets"]
    if set(secrets) != set(SECRET_NAMES) or any(
        not isinstance(value, str) or not value for value in secrets.values()
    ):
        raise ValueError("Backup is missing required credentials")
    for name in SECRET_NAMES[:3]:
        try:
            value = json.loads(secrets[name])
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid credential data: {name}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"Invalid credential data: {name}")
    for name in SECRET_NAMES:
        set_secret(name, secrets[name])


def run_credential_backup(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="buzz credentials")
    parser.add_argument("action", choices=("export", "import"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "export":
            export_credentials(args.path)
        else:
            import_credentials(args.path)
    except (OSError, ValueError, UnicodeError, keyring.errors.KeyringError) as exc:
        logging.error("Credential %s failed: %s", args.action, exc)
        if not getattr(sys, "frozen", False):
            print(f"Credential {args.action} failed: {exc}", file=sys.stderr)
        return 1
    return 0
