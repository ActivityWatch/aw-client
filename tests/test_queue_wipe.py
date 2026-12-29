"""What the server has must not stay readable in the watcher's own queue files."""

import shutil
import threading
from pathlib import Path
from time import monotonic, sleep

import persistqueue
import pytest
import requests as req
from aw_client.client import QueuedRequest, RequestQueue

ENDPOINT = "buckets/window/heartbeat?pulsetime=1"


class Client:
    client_name = "wipe-test"
    testing = True

    def __init__(self) -> None:
        self.sent = 0

    def create_bucket(self, *args, **kwargs) -> None:
        pass

    def _post(self, endpoint, data) -> None:
        self.sent += 1


def _on_disk(path: Path) -> bool:
    # The -shm file is only an index of the log, and Windows locks it while in use.
    return any(
        b"SECRETCLIENT" in f.read_bytes()
        for f in path.iterdir()
        if not f.name.endswith("-shm")
    )


def _eventually(condition) -> bool:
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if condition():
            return True
        sleep(0.05)
    return False


@pytest.fixture()
def path(tmp_path) -> Path:
    return tmp_path / "queue"


@pytest.fixture()
def queue(path):
    rq = RequestQueue(Client(), persistqueue_path=str(path))  # type: ignore
    yield rq
    rq.stop()
    if rq.ident is not None:
        rq.join()


def test_sent_titles_leave_the_files(queue, path):
    queue.WIPE_INTERVAL = 0
    queue.start()
    for i in range(50):
        assert queue.add_request(ENDPOINT, {"title": f"SECRETCLIENT {i}"})
    assert _eventually(lambda: queue.client.sent == 50)
    assert _eventually(lambda: not _on_disk(path))


def test_an_older_versions_leftovers_go_without_a_server(tmp_path, path):
    old = persistqueue.FIFOSQLiteQueue(
        str(tmp_path / "old"), multithreading=True, auto_commit=False
    )
    for i in range(50):
        old.put(QueuedRequest(ENDPOINT, {"title": f"SECRETCLIENT {i}"}))
        old.get()
        old.task_done()
    # As after a kill: a clean close may tidy up, depending on the SQLite build.
    shutil.copytree(tmp_path / "old", path)
    old.close()
    assert _on_disk(path)

    rq = RequestQueue(Client(), persistqueue_path=str(path))  # type: ignore
    rq._try_connect = lambda: False  # type: ignore
    rq.start()
    try:
        assert _eventually(lambda: not _on_disk(path))
    finally:
        rq.stop()
        rq.join()


def test_a_stop_wipes_what_was_sent_and_keeps_what_waits(queue, path):
    connecting = threading.Event()
    queue._try_connect = connecting.set  # returns None: no connection
    queue._attempt_reconnect_interval = 0.01
    for title in ("SECRETCLIENT", "waiting"):
        assert queue.add_request(ENDPOINT, {"title": title})
    queue.start()
    # The wipe at the start is over, so the one at the stop has to do it
    assert connecting.wait(10)
    queue._get_next()
    queue._task_done()
    assert _on_disk(path)
    queue.stop()
    queue.join()
    assert not _on_disk(path)
    assert queue._get_next().data == {"title": "waiting"}


def test_sent_titles_go_while_the_server_is_away(queue, path):
    queue._attempt_reconnect_interval = 0.01
    queue.WIPE_INTERVAL = 0.5
    away = False

    def post(endpoint, data):
        nonlocal away
        if away:
            raise req.exceptions.ConnectionError
        # The server goes away right after the first request
        away = True
        queue._try_connect = lambda: False

    queue.client._post = post
    for title in ("SECRETCLIENT", "waiting"):
        assert queue.add_request(ENDPOINT, {"title": title})
    queue.start()
    assert _eventually(lambda: away and not queue.connected)
    assert _eventually(lambda: not _on_disk(path))
    assert queue._current.data == {"title": "waiting"}


def test_unsent_requests_survive_a_stop(queue, path):
    queue._try_connect = lambda: False
    queue._attempt_reconnect_interval = 0.01
    queue.start()
    assert queue.add_request(ENDPOINT, {"title": "SECRETCLIENT"})
    queue.stop()
    queue.join()
    assert _on_disk(path)
    assert queue._persistqueue.qsize() == 1
