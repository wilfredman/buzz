from pathlib import Path

import pytest
from google.auth.credentials import AnonymousCredentials
from googleapiclient import discovery_cache
from googleapiclient.discovery import build

from bundle_filters import filter_bundle_data


def test_filter_bundle_data_keeps_runtime_files_and_gmail_discovery():
    data = [
        ("torch\\lib\\dnnl.lib", "dnnl.lib", "DATA"),
        ("torch\\lib\\torch_cpu.dll", "torch_cpu.dll", "BINARY"),
        ("another\\lib\\example.lib", "example.lib", "DATA"),
        ("googleapiclient\\discovery_cache\\documents\\gmail.v1.json", "gmail", "DATA"),
        ("googleapiclient/discovery_cache/documents/drive.v3.json", "drive", "DATA"),
    ]

    assert filter_bundle_data(data) == [data[1], data[2], data[3]]


def test_filter_bundle_data_requires_gmail_discovery():
    with pytest.raises(ValueError, match="Gmail API discovery document"):
        filter_bundle_data([
            ("googleapiclient/discovery_cache/documents/drive.v3.json", "drive", "DATA"),
        ])


def test_gmail_client_works_with_only_gmail_discovery(monkeypatch, tmp_path):
    gmail_document = Path(discovery_cache.DISCOVERY_DOC_DIR) / "gmail.v1.json"
    (tmp_path / gmail_document.name).write_bytes(gmail_document.read_bytes())
    monkeypatch.setattr(discovery_cache, "DISCOVERY_DOC_DIR", str(tmp_path))

    service = build("gmail", "v1", credentials=AnonymousCredentials())

    assert service._rootDesc["id"] == "gmail:v1"
