"""Offline tests for config loading."""

import json

import pytest

from ukmfolio_mcp.config import load_config


def _write(tmp_path, **extra):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"username": "a", "password": "b", **extra}))
    return p


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("UKMFOLIO_DOWNLOAD_MODE", raising=False)
    monkeypatch.delenv("UKMFOLIO_DOWNLOAD_DIR", raising=False)


def test_download_defaults(tmp_path):
    config = load_config(_write(tmp_path))
    assert config.download_mode == "link"
    assert config.download_dir is None


def test_download_mode_from_file_and_env(tmp_path, monkeypatch):
    path = _write(tmp_path, download_mode="Local")
    assert load_config(path).download_mode == "local"
    monkeypatch.setenv("UKMFOLIO_DOWNLOAD_MODE", "link")
    assert load_config(path).download_mode == "link"


def test_invalid_download_mode_rejected(tmp_path):
    with pytest.raises(ValueError, match="download_mode"):
        load_config(_write(tmp_path, download_mode="ftp"))


def test_download_dir_from_file_and_env(tmp_path, monkeypatch):
    path = _write(tmp_path, download_dir="/data/folio")
    assert load_config(path).download_dir == "/data/folio"
    monkeypatch.setenv("UKMFOLIO_DOWNLOAD_DIR", "/env/folio")
    assert load_config(path).download_dir == "/env/folio"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_blank_download_dir_means_no_default(tmp_path, value):
    assert load_config(_write(tmp_path, download_dir=value)).download_dir is None


def test_relative_download_dir_rejected(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        load_config(_write(tmp_path, download_dir="downloads"))
