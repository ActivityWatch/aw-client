"""Buckets registered for the request queue must survive disconnect()/connect()."""

import pytest
import requests
import tomlkit

from aw_client import ActivityWatchClient
from aw_client import client as client_module
from aw_client.config import default_config


@pytest.fixture
def created():
    return []


@pytest.fixture
def client(monkeypatch, tmp_path, created):
    config = tomlkit.parse(default_config)
    monkeypatch.setattr(client_module, "load_config", lambda: config)
    monkeypatch.setattr(client_module, "SingleInstance", lambda name, lockfile: name)
    monkeypatch.setattr(client_module, "get_data_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *args, **kwargs: None
    )
    monkeypatch.setenv("AW_PROFILE", "testing")
    client = ActivityWatchClient("reconnect-test", testing=True)
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data, timeout=None: created.append(endpoint)
    )
    return client


def replace_queue(client, monkeypatch):
    # The thread was never started, so there is nothing to join.
    old = client.request_queue
    monkeypatch.setattr(old, "join", lambda: None)
    client.disconnect()
    assert client.request_queue is not old


def test_registered_buckets_survive_reconnect(client, created, monkeypatch):
    # The server is down, so the first queue never gets to create the bucket.
    client.create_bucket("aw-watcher-test_host", "test", queued=True)
    replace_queue(client, monkeypatch)

    assert client.request_queue._try_connect() is True
    assert created == ["buckets/aw-watcher-test_host"]


def test_registering_again_after_reconnect_adds_no_duplicate(
    client, created, monkeypatch
):
    client.create_bucket("bucket", "test", queued=True)
    replace_queue(client, monkeypatch)
    client.create_bucket("bucket", "test", queued=True)

    assert client.request_queue._try_connect() is True
    assert created == ["buckets/bucket"]


def test_deleted_bucket_is_not_recreated(client, created, monkeypatch):
    monkeypatch.setattr(client, "_delete", lambda endpoint: None)
    client.create_bucket("deleted", "test", queued=True)
    client.create_bucket("retained", "test", queued=True)
    client.delete_bucket("deleted")
    replace_queue(client, monkeypatch)

    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]


def test_failed_delete_keeps_registration(client, created, monkeypatch):
    def fail(endpoint):
        raise requests.HTTPError("delete failed")

    monkeypatch.setattr(client, "_delete", fail)
    client.create_bucket("retained", "test", queued=True)
    with pytest.raises(requests.HTTPError):
        client.delete_bucket("retained")
    replace_queue(client, monkeypatch)

    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]
