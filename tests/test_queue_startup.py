"""Concurrent watcher startup must tolerate a shared queue directory."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import List, cast

import pytest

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


@pytest.mark.parametrize("racing_dir", ["config", "cache"])
@pytest.mark.parametrize("watcher", ["aw-watcher-window", "aw-watcher-afk"])
def test_client_startup_tolerates_directory_race(
    tmp_path, monkeypatch, racing_dir, watcher
):
    """Exercise the full startup with released aw-core's real dir helpers."""
    import aw_core.dirs

    for kind in ("config", "cache", "data"):
        monkeypatch.setattr(
            aw_core.dirs.platformdirs,
            f"user_{kind}_dir",
            lambda *args, _kind=kind, **kwargs: str(tmp_path / _kind),
        )
    monkeypatch.delenv("AW_PROFILE", raising=False)
    leaf = "aw-client" if racing_dir == "config" else "client_locks"
    target = tmp_path / racing_dir / leaf
    makedirs = os.makedirs
    raced: List[str] = []

    def lose_creation_race(path, *args, **kwargs):
        if os.fspath(path) == str(target) and not raced:
            raced.append(path)
            # Another watcher creates the directory after ensure_path_exists'
            # exists check, but before this watcher's makedirs call.
            makedirs(path, exist_ok=True)
        return makedirs(path, *args, **kwargs)

    monkeypatch.setattr(aw_core.dirs.os, "makedirs", lose_creation_race)

    client = ActivityWatchClient(watcher)
    client._claim_name()

    assert raced == [str(target)]
    assert target.is_dir()
    assert client.request_queue.add_request("buckets/startup/heartbeat", {"data": {}})
