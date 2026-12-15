"""Concurrent watcher startup must tolerate a shared queue directory."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from aw_client.client import RequestQueue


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

    def start_queue(name):
        client = SimpleNamespace(client_name=name, testing=False)
        return RequestQueue(client)

    with ThreadPoolExecutor(max_workers=2) as pool:
        queues = list(pool.map(start_queue, ["aw-watcher-window", "aw-watcher-afk"]))

    assert queued_dir.is_dir()
    assert len({queue.persistqueue_path for queue in queues}) == 2
    for queue in queues:
        assert queue.add_request("buckets/startup/heartbeat", {"data": {}})
