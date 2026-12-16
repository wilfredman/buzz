import json

import pytest

from buzz.store import credential_backup


@pytest.fixture
def credentials():
    return {
        "gmail.oauth.credentials": '{"installed":{"client_id":"test"}}',
        "gmail.oauth.token": '{"refresh_token":"test"}',
        "gmail.pubsub.service_account": '{"type":"service_account"}',
        "buzz.web.password": "test-password",
    }


def test_export_and_import_preserves_backup(tmp_path, monkeypatch, credentials):
    backup = tmp_path / "buzz-credentials.json"
    monkeypatch.setattr(credential_backup, "get_secret", credentials.get)
    restored = {}
    monkeypatch.setattr(credential_backup, "set_secret", restored.__setitem__)

    credential_backup.export_credentials(backup)
    original = backup.read_bytes()
    credential_backup.import_credentials(backup)

    assert restored == credentials
    assert backup.read_bytes() == original
    with pytest.raises(FileExistsError):
        credential_backup.export_credentials(backup)


def test_export_rejects_missing_credentials(tmp_path, monkeypatch, credentials):
    del credentials["gmail.oauth.token"]
    monkeypatch.setattr(credential_backup, "get_secret", credentials.get)
    backup = tmp_path / "buzz-credentials.json"

    with pytest.raises(ValueError, match="gmail.oauth.token"):
        credential_backup.export_credentials(backup)
    assert not backup.exists()


@pytest.mark.parametrize("invalid", ["missing", "malformed"])
def test_import_validates_before_replacing_credentials(
    tmp_path, monkeypatch, credentials, invalid
):
    if invalid == "missing":
        del credentials["gmail.oauth.token"]
    else:
        credentials["gmail.pubsub.service_account"] = "{"
    backup = tmp_path / "buzz-credentials.json"
    backup.write_text(json.dumps({"version": 1, "secrets": credentials}))
    restored = {}
    monkeypatch.setattr(credential_backup, "set_secret", restored.__setitem__)

    with pytest.raises(ValueError):
        credential_backup.import_credentials(backup)
    assert restored == {}


def test_command_reports_import_error(tmp_path, capsys):
    result = credential_backup.run_credential_backup(
        ["import", str(tmp_path / "missing.json")]
    )
    assert result == 1
    assert "Credential import failed" in capsys.readouterr().err
