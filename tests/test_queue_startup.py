"""Concurrent watcher startup must tolerate a shared queue directory."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import cast

from aw_client.client import ActivityWatchClient, RequestQueue


def _fake_client(name: str) -> ActivityWatchClient:
    # RequestQueue only reads client_name, testing and profile during __init__.
    return cast(
        ActivityWatchClient,
        SimpleNamespace(client_name=name, testing=False, profile=None),
    )


def test_watchers_create_shared_queue_directory_concurrently(tmp_path, monkeypatch):
    # Windows bundle E2E starts both watchers against a fresh aw-client data dir.
    queued_dir = tmp_path / "queued"
    monkeypatch.setattr("aw_client.client.get_data_dir", lambda _: str(tmp_path))
    makedirs = os.makedirs
    ready = threading.Barrier(2)

    def simultaneous_makedirs(path, *args, **kwargs):
        if os.fspath(path) == str(queued_dir):
            # Both callers have reached mkdir before either creates the directory.
            ready.wait(timeout=5)
        return makedirs(path, *args, **kwargs)

    monkeypatch.setattr("aw_client.client.os.makedirs", simultaneous_makedirs)

    with ThreadPoolExecutor(max_workers=2) as pool:
        queues = list(
            pool.map(_fake_client_queue, ["aw-watcher-window", "aw-watcher-afk"])
        )

    assert queued_dir.is_dir()
    assert len({queue.persistqueue_path for queue in queues}) == 2
    for queue in queues:
        assert queue.add_request("buckets/startup/heartbeat", {"data": {}})


def _fake_client_queue(name: str) -> RequestQueue:
    return RequestQueue(_fake_client(name))


def test_data_dir_creation_race_is_tolerated(tmp_path, monkeypatch):
    """aw_core's ensure_path_exists is check-then-create (aw-core <= 0.5.18):
    a watcher that loses the race gets FileExistsError from get_data_dir."""
    calls = []

    def racing_get_data_dir(name):
        calls.append(name)
        if len(calls) == 1:
            raise FileExistsError(17, "File exists", str(tmp_path))
        return str(tmp_path)

    monkeypatch.setattr("aw_client.client.get_data_dir", racing_get_data_dir)

    queue = RequestQueue(_fake_client("aw-watcher-window"))

    assert calls == ["aw-client", "aw-client"]
    assert queue.persistqueue_path.startswith(str(tmp_path))
    assert (tmp_path / "queued").is_dir()
