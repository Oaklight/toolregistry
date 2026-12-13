"""Tests for the file-backed API key store."""

from __future__ import annotations

import os
import stat

import pytest

from toolregistry.api_keys import (
    MAX_VALUE_LENGTH,
    KeyStore,
    mask_value,
    validate_key_name,
)


def test_set_get_delete_roundtrip(tmp_path):
    store = KeyStore(tmp_path / "keys.json")
    assert store.load() == {}
    store.set("BRAVE_API_KEY", "  secret-value  ")
    assert store.get("BRAVE_API_KEY") == "secret-value"
    assert store.names() == ["BRAVE_API_KEY"]
    assert store.delete("BRAVE_API_KEY") is True
    assert store.delete("BRAVE_API_KEY") is False
    assert store.load() == {}


def test_store_file_is_owner_only(tmp_path):
    path = tmp_path / "keys.json"
    KeyStore(path).set("TAVILY_API_KEY", "tvly-x")
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == stat.S_IRUSR | stat.S_IWUSR


def test_surrounding_environment_wins_by_default(tmp_path):
    store = KeyStore(tmp_path / "keys.json")
    store.set("SERPER_API_KEY", "from-store")
    environ: dict[str, str] = {"SERPER_API_KEY": "from-process"}
    assert store.apply_to_environ(environ) == []
    assert environ["SERPER_API_KEY"] == "from-process"
    applied = store.apply_to_environ(environ, override=True)
    assert applied == ["SERPER_API_KEY"]
    assert environ["SERPER_API_KEY"] == "from-store"


def test_corrupt_store_is_treated_as_empty(tmp_path):
    path = tmp_path / "keys.json"
    path.write_text("{not json", encoding="utf-8")
    assert KeyStore(path).load() == {}


@pytest.mark.parametrize("name", ["1BAD", "has-dash", "", "has space"])
def test_invalid_names_rejected(name):
    with pytest.raises(ValueError):
        validate_key_name(name)


def test_value_limits(tmp_path):
    store = KeyStore(tmp_path / "keys.json")
    with pytest.raises(ValueError):
        store.set("GOOD_NAME", "   ")
    with pytest.raises(ValueError):
        store.set("GOOD_NAME", "x" * (MAX_VALUE_LENGTH + 1))


def test_mask_never_reveals_the_whole_value():
    assert mask_value("") == ""
    assert mask_value("short") == "…"
    assert mask_value("abcdefghijkl") == "abcd…ijkl"
    assert "secret" not in mask_value("secret")
