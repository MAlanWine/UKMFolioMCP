"""Offline tests for UKMFolioClient download handling (no network)."""

import pytest

from ukmfolio_mcp.client import UKMFolioClient
from ukmfolio_mcp.config import Config


def _client(monkeypatch, download_dir=None):
    c = UKMFolioClient(Config(username="u", password="p", download_dir=download_dir))
    monkeypatch.setattr(c, "_resolve_for_download",
                        lambda cmid, t: ({"cmid": cmid, "type": t, "files": []}, []))
    return c


def test_local_download_falls_back_to_config_dir(monkeypatch, tmp_path):
    c = _client(monkeypatch, str(tmp_path / "default"))
    assert c.download_document(1)["download_dir"] == str((tmp_path / "default").resolve())


def test_passed_dir_overrides_config_dir(monkeypatch, tmp_path):
    c = _client(monkeypatch, str(tmp_path / "default"))
    out = c.download_document(1, download_dir=str(tmp_path / "mine"))
    assert out["download_dir"] == str((tmp_path / "mine").resolve())
    assert not (tmp_path / "default").exists()


def test_no_dir_anywhere_is_an_error(monkeypatch):
    with pytest.raises(ValueError, match="download_dir is required"):
        _client(monkeypatch).download_document(1)
