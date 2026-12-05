"""Buckets registered for the request queue must survive disconnect()/connect()."""

import threading

import pytest
import requests
import tomlkit

from aw_client import ActivityWatchClient
from aw_client import client as client_module
from aw_client.config import default_config


@pytest.fixture
def client(monkeypatch, tmp_path):
    config = tomlkit.parse(default_config)
    monkeypatch.setattr(client_module, "load_config", lambda: config)
    monkeypatch.setattr(client_module, "SingleInstance", lambda name: name)
    monkeypatch.setattr(client_module, "get_data_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *args, **kwargs: None
    )
    monkeypatch.delenv("AW_PROFILE", raising=False)
    return ActivityWatchClient("reconnect-test", testing=True)


def replace_queue_while_offline(client, monkeypatch):
    attempted = threading.Event()

    def try_connect():
        attempted.set()
        return False

    queue = client.request_queue
    monkeypatch.setattr(queue, "_try_connect", try_connect)
    client.connect()
    try:
        # run() clears the stop flag on entry: wait until it has started before
        # stopping it, otherwise an immediate disconnect() can hang in join().
        assert attempted.wait(timeout=5)
    finally:
        queue.stop()
        queue.join(timeout=5)
    assert not queue.is_alive()
    client.disconnect()


def test_registered_buckets_survive_reconnect(client, monkeypatch):
    created = []
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )

    # Server is down: the queue thread cannot create the bucket yet.
    client.create_bucket("aw-watcher-test_host", "test", queued=True)
    replace_queue_while_offline(client, monkeypatch)

    # The replacement queue must still know which buckets to create, otherwise
    # every queued heartbeat 404s once the server comes up and is dropped.
    assert client.request_queue._try_connect() is True
    assert created == ["buckets/aw-watcher-test_host"]


@pytest.mark.parametrize("force", [False, True])
def test_deleted_bucket_is_not_recreated(client, monkeypatch, force):
    created = []
    deleted = []
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )
    monkeypatch.setattr(client, "_delete", lambda endpoint: deleted.append(endpoint))
    client.create_bucket("deleted", "test", queued=True)
    client.create_bucket("retained", "test", queued=True)
    client.create_bucket("deleted", "test", queued=True)

    client.delete_bucket("deleted", force=force)
    assert deleted == ["buckets/deleted" + ("?force=1" if force else "")]
    # Also exercise reconnect without replacing the worker.
    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]
    created.clear()
    replace_queue_while_offline(client, monkeypatch)
    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]


def test_failed_delete_keeps_registration(client, monkeypatch):
    created = []
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )

    def fail_delete(endpoint):
        raise requests.HTTPError("delete failed")

    monkeypatch.setattr(client, "_delete", fail_delete)
    client.create_bucket("retained", "test", queued=True)
    with pytest.raises(requests.HTTPError, match="delete failed"):
        client.delete_bucket("retained")

    replace_queue_while_offline(client, monkeypatch)
    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]


def test_delete_of_missing_bucket_forgets_registration(client, monkeypatch):
    created = []
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )

    def not_found(endpoint):
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError("404 Not Found", response=response)

    monkeypatch.setattr(client, "_delete", not_found)
    client.create_bucket("gone", "test", queued=True)
    client.create_bucket("retained", "test", queued=True)
    # The error still reaches the caller, but the bucket is already absent,
    # so reconnect must not recreate it.
    with pytest.raises(requests.HTTPError):
        client.delete_bucket("gone")

    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]


def test_bucket_deleted_during_reconnect_is_not_created(client, monkeypatch):
    log = []
    creating = threading.Event()
    release = threading.Event()

    def post(endpoint, data):
        log.append(("create", endpoint))
        creating.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(
        client, "_delete", lambda endpoint: log.append(("delete", endpoint))
    )
    client.create_bucket("retained", "test", queued=True)
    client.create_bucket("deleted", "test", queued=True)

    reconnect = threading.Thread(target=client.request_queue._try_connect)
    reconnect.start()
    try:
        assert creating.wait(timeout=5)
        # The creation pass is stalled on "retained": the delete must neither
        # wait for it nor be undone by the rest of the pass.
        client.delete_bucket("deleted")
    finally:
        release.set()
        reconnect.join(timeout=5)
    assert not reconnect.is_alive()
    assert log == [("create", "buckets/retained"), ("delete", "buckets/deleted")]


@pytest.mark.parametrize("stalled", ["create", "delete"])
def test_offline_registration_does_not_wait_for_a_stalled_server(
    client, monkeypatch, stalled
):
    """Requests have no timeout, so registering must not wait behind one."""
    requested = threading.Event()
    release = threading.Event()

    def stall(*args):
        requested.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(client, "_post", stall)
    monkeypatch.setattr(client, "_delete", stall)
    client.create_bucket("a", "test", queued=True)
    if stalled == "create":
        request = threading.Thread(target=client.request_queue._try_connect)
    else:
        request = threading.Thread(target=client.delete_bucket, args=("a",))
    request.start()
    try:
        assert requested.wait(timeout=5)
        assert not client.request_queue.connected
        register = threading.Thread(
            target=client.create_bucket,
            args=("b", "test"),
            kwargs={"queued": True},
            daemon=True,
        )
        register.start()
        register.join(timeout=2)
        assert not register.is_alive()
    finally:
        release.set()
        request.join(timeout=5)
    assert not request.is_alive()
    assert "b" in [bucket.id for bucket in client._registered_buckets]


def test_stalled_delete_does_not_block_disconnect(client, monkeypatch):
    deleting = threading.Event()
    release = threading.Event()

    def delete(endpoint):
        deleting.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(client, "_post", lambda endpoint, data: None)
    monkeypatch.setattr(client, "_delete", delete)
    client.create_bucket("deleted", "test", queued=True)

    deleter = threading.Thread(target=client.delete_bucket, args=("deleted",))
    deleter.start()
    try:
        assert deleting.wait(timeout=5)
        # Wait until run() has started (it clears the stop flag on entry);
        # stop() must still end it.
        queue = client.request_queue
        connecting = threading.Event()
        try_connect = queue._try_connect

        def signal_then_connect():
            connecting.set()
            return try_connect()

        monkeypatch.setattr(queue, "_try_connect", signal_then_connect)
        client.connect()
        assert connecting.wait(timeout=5)
        disconnect = threading.Thread(target=client.disconnect, daemon=True)
        disconnect.start()
        disconnect.join(timeout=3)
        assert not disconnect.is_alive()
    finally:
        release.set()
        deleter.join(timeout=5)
    assert not deleter.is_alive()


def test_delete_in_flight_is_not_undone_by_queue_replacement(client, monkeypatch):
    created = []
    deleting = threading.Event()
    release = threading.Event()

    def delete(endpoint):
        deleting.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )
    monkeypatch.setattr(client, "_delete", delete)
    client.create_bucket("deleted", "test", queued=True)
    client.create_bucket("retained", "test", queued=True)

    deleter = threading.Thread(target=client.delete_bucket, args=("deleted",))
    deleter.start()
    try:
        assert deleting.wait(timeout=5)
        # Replace the worker while the DELETE is still in flight. The new
        # worker must share the registrations, not hold a copy taken now.
        old_queue = client.request_queue
        replace_queue_while_offline(client, monkeypatch)
        assert client.request_queue is not old_queue
        assert client.request_queue._registered_buckets is (
            old_queue._registered_buckets
        )
    finally:
        release.set()
        deleter.join(timeout=5)
    assert not deleter.is_alive()

    assert client.request_queue._try_connect() is True
    assert created == ["buckets/retained"]


def test_bucket_registered_during_reconnect_is_created(client, monkeypatch):
    created = []

    def post(endpoint, data):
        created.append(endpoint)
        if endpoint == "buckets/existing":
            client.create_bucket("concurrent", "test", queued=True)

    monkeypatch.setattr(client, "_post", post)
    client.create_bucket("existing", "test", queued=True)
    assert client.request_queue._try_connect() is True
    assert created == ["buckets/existing", "buckets/concurrent"]


def test_registration_waiting_through_queue_replacement_is_created(client, monkeypatch):
    created = []
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )
    lock = client._buckets_lock
    waiting = threading.Event()

    class SignalOnAcquire:
        def acquire(self, *args, **kwargs):
            waiting.set()
            return lock.acquire(*args, **kwargs)

        def release(self):
            lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *args):
            self.release()

    monkeypatch.setattr(client, "_buckets_lock", SignalOnAcquire())
    old_queue = client.request_queue
    assert not old_queue.connected

    lock.acquire()
    registration = threading.Thread(
        target=client.create_bucket, args=("late", "test"), kwargs={"queued": True}
    )
    registration.start()
    try:
        assert waiting.wait(timeout=5)
        # While the registration waits, disconnect() replaces the queue and the
        # new worker finishes its creation pass, which ran before "late" was
        # registered.
        new_queue = client_module.RequestQueue(
            client, persistqueue_path=old_queue.persistqueue_path
        )
        client.request_queue = new_queue
        new_queue.connected = True
    finally:
        lock.release()
    registration.join(timeout=5)
    assert not registration.is_alive()

    assert created == ["buckets/late"]


def test_bucket_recreated_during_reconnect_is_created_again(client, monkeypatch):
    created = []
    creating_b = threading.Event()
    release = threading.Event()

    def post(endpoint, data):
        created.append(endpoint)
        if endpoint == "buckets/b":
            creating_b.set()
            assert release.wait(timeout=5)

    monkeypatch.setattr(client, "_post", post)
    monkeypatch.setattr(client, "_delete", lambda endpoint: None)
    client.create_bucket("a", "test", queued=True)
    client.create_bucket("b", "test", queued=True)

    reconnect = threading.Thread(target=client.request_queue._try_connect)
    reconnect.start()
    try:
        assert creating_b.wait(timeout=5)
        # "a" is created and the pass is stalled on "b". Delete and register "a"
        # again with the same type: the new registration equals the old one but
        # was never created, and the queue is not connected yet, so nothing else
        # will POST it.
        client.delete_bucket("a")
        client.create_bucket("a", "test", queued=True)
    finally:
        release.set()
        reconnect.join(timeout=5)
    assert not reconnect.is_alive()
    assert created == ["buckets/a", "buckets/b", "buckets/a"]


def test_failed_delete_after_reconnect_recreates_the_bucket(client, monkeypatch):
    created = []
    deleting = threading.Event()
    release = threading.Event()

    def delete(endpoint):
        deleting.set()
        assert release.wait(timeout=5)
        raise requests.HTTPError("delete failed")

    monkeypatch.setattr(
        client, "_post", lambda endpoint, data: created.append(endpoint)
    )
    monkeypatch.setattr(client, "_delete", delete)
    client.create_bucket("a", "test", queued=True)

    errors = []

    def delete_a():
        try:
            client.delete_bucket("a")
        except requests.HTTPError as e:
            errors.append(e)

    deleter = threading.Thread(target=delete_a)
    deleter.start()
    try:
        assert deleting.wait(timeout=5)
        # The DELETE is pending, so "a" is not registered: this pass has nothing
        # to create and the queue becomes connected.
        assert client.request_queue._try_connect() is True
        assert created == []
    finally:
        release.set()
        deleter.join(timeout=5)
    assert not deleter.is_alive()
    assert len(errors) == 1
    # The bucket may still exist, but it was never created by this client: the
    # restored registration must be created now, not on a reconnect that never
    # comes.
    assert created == ["buckets/a"]
