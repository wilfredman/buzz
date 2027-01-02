import json
import subprocess

import pytest

from buzz import build_info


def test_build_info_cli_stamps_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "42")
    monkeypatch.setenv("GITHUB_RUN_ID", "987")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    subprocess.run(
        ["uv", "run", "--no-project", "python", "-m", "buzz.build_info", str(tmp_path)],
        check=True, capture_output=True, text=True,
    )
    assert json.loads((tmp_path / build_info.BUILD_INFO_FILENAME).read_text(
        encoding="utf-8"
    )) == {"run_number": "42", "run_id": "987", "run_attempt": "2"}


def test_build_info_is_restamped_for_each_workflow_run(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "42")
    monkeypatch.setenv("GITHUB_RUN_ID", "987")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(build_info.sys, "frozen", True, raising=False)
    monkeypatch.setattr(build_info.sys, "executable", str(tmp_path / "Buzz.exe"))

    build_info.write_build_info(tmp_path)
    assert build_info.get_build_version() == "42.1 (run 987)"

    monkeypatch.setenv("GITHUB_RUN_ID", "988")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    build_info.write_build_info(tmp_path)
    assert build_info.get_build_version() == "42.2 (run 988)"


def test_build_info_rejects_missing_identifiers_without_overwriting(tmp_path, monkeypatch):
    path = tmp_path / build_info.BUILD_INFO_FILENAME
    path.write_text("existing", encoding="utf-8")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    with pytest.raises(ValueError, match="missing or invalid"):
        build_info.write_build_info(tmp_path)
    assert path.read_text(encoding="utf-8") == "existing"


@pytest.mark.parametrize("contents", [None, "not json", json.dumps({"run_number": "1"})])
def test_installed_build_reports_unavailable_metadata(tmp_path, monkeypatch, contents, caplog):
    monkeypatch.setattr(build_info.sys, "frozen", True, raising=False)
    monkeypatch.setattr(build_info.sys, "executable", str(tmp_path / "Buzz.exe"))
    if contents is not None:
        (tmp_path / build_info.BUILD_INFO_FILENAME).write_text(contents, encoding="utf-8")

    assert build_info.get_build_version() == "Unavailable"
    assert "Could not read build information" in caplog.text


def test_source_build_is_identified_as_development(monkeypatch):
    monkeypatch.setattr(build_info.sys, "frozen", False, raising=False)
    assert build_info.get_build_version() == "Development"
