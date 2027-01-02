"""The file that remembers cameras set up for Wi-Fi."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from gomaxwebcam.transport.cohn_persistence import (
    CohnCredentialStore,
    StoredCOHNCredentials,
    get_default_db_path,
)

pytestmark = pytest.mark.no_gopro_needed


def creds(serial: str = "1234", ip: str = "192.168.1.5", **changes: str) -> StoredCOHNCredentials:
    fields = {"username": "gopro", "password": "pw", "certificate": "PEM", **changes}
    return StoredCOHNCredentials(ip_address=ip, camera_serial=serial, **fields)


@pytest.fixture
def store(tmp_path) -> CohnCredentialStore:
    return CohnCredentialStore(tmp_path / "new folder" / "cohn_db.json")


def test_default_path_is_next_to_the_settings(tmp_path):
    with patch("gomaxwebcam.transport.cohn_persistence.config_dir", return_value=tmp_path / "x"):
        assert get_default_db_path() == tmp_path / "x" / "cohn_db.json"
        assert (tmp_path / "x").is_dir()


def test_nothing_stored(store):
    assert store.list_cameras() == []
    assert store.load_credentials("1234") is None
    assert not store.has_valid_credentials("1234")
    assert not store.remove_credentials("1234")
    assert not store.db_path.exists()       # Reading creates no file


def test_store_and_load(store):
    assert store.store_credentials(creds())
    assert store.load_credentials("1234") == creds()
    assert store.has_valid_credentials("1234")
    assert CohnCredentialStore(store.db_path).list_cameras() == [creds()]


def test_the_latest_setup_is_last(store):
    for c in (creds("1111"), creds("2222"), creds("1111", ip="192.168.1.9")):
        store.store_credentials(c)
    assert store.list_cameras() == [creds("2222"), creds("1111", ip="192.168.1.9")]


def test_remove_and_invalidate(store):
    store.store_credentials(creds("1111"))
    store.store_credentials(creds("2222"))
    assert store.remove_credentials("1111")
    assert store.invalidate_credentials("2222")
    assert store.list_cameras() == []
    assert not store.remove_credentials("")


def test_incomplete_entries_are_listed_but_not_used(store):
    store.store_credentials(creds(password=""))
    assert not store.list_cameras()[0].is_valid
    assert store.load_credentials("1234") is None


def test_serial_is_required(store):
    assert not store.store_credentials(creds(serial=""))


@pytest.mark.parametrize("entry", [
    {"serial": "1234", "credentials": {"ip_address": "192.168.1.5", "username": "gopro",
                                       "password": "pw", "certificate": "PEM"}},
    {"camera_serial": "1234", "ip_address": "192.168.1.5", "username": "gopro",
     "password": "pw", "certificate": "PEM"},
])
def test_reads_files_of_earlier_versions(tmp_path, entry):
    path = tmp_path / "cohn_db.json"
    path.write_text(json.dumps({"_default": {"3": entry}}), encoding="utf-8")
    store = CohnCredentialStore(path)
    assert store.load_credentials("1234") == creds()
    store.store_credentials(creds("5678"))
    assert [c.camera_serial for c in store.list_cameras()] == ["1234", "5678"]


@pytest.mark.parametrize("content", ["not json", "[]", '{"_default": []}'])
def test_damaged_file(tmp_path, content):
    path = tmp_path / "cohn_db.json"
    path.write_text(content, encoding="utf-8")
    store = CohnCredentialStore(path)
    assert store.list_cameras() == []
    assert not store.remove_credentials("1234")
    assert store.store_credentials(creds())     # Setting up again repairs it
    assert store.load_credentials("1234") == creds()


def test_empty_file(tmp_path):
    (tmp_path / "cohn_db.json").touch()
    assert CohnCredentialStore(tmp_path / "cohn_db.json").list_cameras() == []


def test_a_failed_write_keeps_the_old_file(store):
    store.store_credentials(creds())
    with patch.object(os, "replace", side_effect=OSError("disk full")):
        assert not store.store_credentials(creds("5678"))
    assert store.list_cameras() == [creds()]


def test_to_dict():
    assert creds().to_dict() == {
        "ip_address": "192.168.1.5", "username": "gopro", "password": "pw", "certificate": "PEM",
        "camera_serial": "1234", "is_valid": True,
    }
