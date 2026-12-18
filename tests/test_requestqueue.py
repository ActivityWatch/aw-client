"""
Tests the often-buggy request queue.

WARNING: A shitload of mocking ahead

It is said about testing that it makes you able to refactorize
with confidence, and I need some of that right now.
"""

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from time import sleep
from logging import basicConfig, DEBUG, WARNING

basicConfig(level=DEBUG)

import persistqueue
import pytest
import requests

from aw_client.client import RequestQueue

_BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _heartbeat(offset_s, duration_s=10.0, data=None):
    return {
        "timestamp": (_BASE + timedelta(seconds=offset_s)).isoformat(),
        "duration": duration_s,
        "data": {"status": "not-afk"} if data is None else data,
    }


class MockClient:
    client_name = "Mock"

    def __init__(self):
        self.testing = True
        self.create_bucket_calls = []

    def get_buckets(self, *args, **kwargs):
        print("Called get_buckets")
        return [{"id": "test", "name": "Test"}]

    def create_bucket(self, *args, **kwargs):
        self.create_bucket_calls.append((args, kwargs))
        print("Called create_bucket")

    def _post(self, *args, **kwargs):
        print(args, kwargs)
        return requests.Response()


def test_basic():
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore

    # Mockeypatching
    rq._try_connect = lambda: True  # type: ignore
    rq.connected = True

    rq.start()
    rq.add_request("/api/0/buckets/test/heartbeat", {})
    sleep(1)
    rq.stop()
    rq.join()


def test_complex():
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore

    # Mockeypatching
    rq._try_connect = lambda: False  # type: ignore

    rq.start()
    sleep(1)
    rq.stop()
    rq.join()


def test_register_bucket_creates_immediately_when_connected():
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore
    rq.connected = True

    rq.register_bucket("test-bucket", "test-type")

    assert client.create_bucket_calls == [(("test-bucket", "test-type"), {})]


def test_register_bucket_marks_queue_disconnected_on_create_failure():
    class FailingClient(MockClient):
        def create_bucket(self, *args, **kwargs):
            super().create_bucket(*args, **kwargs)
            raise requests.exceptions.ConnectionError()

    client = FailingClient()
    rq = RequestQueue(client)  # type: ignore
    rq.connected = True

    rq.register_bucket("test-bucket", "test-type")

    assert rq.connected is False
    assert client.create_bucket_calls == [(("test-bucket", "test-type"), {})]


def test_wait_for_queue_empty_basic():
    """Queue empties normally while connected and running."""
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore
    rq.start()

    rq.add_request("/api/0/buckets/test/heartbeat", {})
    result = rq.wait_for_queue_empty(timeout=5)

    rq.stop()
    rq.join()
    assert result is True


def test_wait_for_queue_empty_not_running():
    """Returns True immediately if the queue thread isn't running."""
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore
    # Thread never started, should return True instantly
    result = rq.wait_for_queue_empty(timeout=5)
    assert result is True


def test_wait_for_queue_empty_pending_not_running():
    """Returns False when requests are pending but the thread isn't running."""
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore
    # Nothing can flush this request: the thread was never started.
    rq.add_request("/api/0/buckets/test/heartbeat", {})
    result = rq.wait_for_queue_empty(timeout=5)
    assert result is False


def test_wait_for_queue_empty_timeout():
    """Returns False if the queue doesn't empty before the timeout."""
    import unittest.mock as mock

    client = MockClient()
    rq = RequestQueue(client)  # type: ignore

    # Block _post until the test releases it, so the queue can't empty before
    # the timeout without adding a multi-second sleep to every run.
    release = threading.Event()

    def slow_post(endpoint, data):
        release.wait(10)

    with mock.patch.object(client, "_post", slow_post):
        rq.start()
        rq.add_request("/api/0/buckets/test/heartbeat", {})
        try:
            result = rq.wait_for_queue_empty(timeout=0.5)
        finally:
            release.set()
            rq.stop()
            rq.join()

    assert result is False


def test_add_request_disk_full(caplog):
    """Ensures that add_request doesn't crash if the queue can't be written to disk"""
    client = MockClient()
    rq = RequestQueue(client)  # type: ignore

    def raise_oserror(*args, **kwargs):
        raise OSError("No space left on device")

    rq._persistqueue.put = raise_oserror  # type: ignore

    # Should not raise, the OSError should be caught internally and logged instead
    with caplog.at_level(WARNING, logger="aw_client.client"):
        assert rq.add_request("/api/0/buckets/test/heartbeat", {}) is False
        # A sustained failure warns once, not once per heartbeat
        assert rq.add_request("/api/0/buckets/test/heartbeat", {}) is False

    warnings = [r for r in caplog.records if "Failed to queue request" in r.message]
    assert len(warnings) == 1


def test_add_request_sqlite_full_then_recovers(tmp_path):
    """A real full SQLite database raises OperationalError, not OSError."""
    client = MockClient()
    rq = RequestQueue(client, persistqueue_path=str(tmp_path / "q"))  # type: ignore
    putter = rq._persistqueue._putter
    putter.execute("PRAGMA max_page_count=3")  # type: ignore

    data = {"data": "x" * 500}
    results = [rq.add_request("/api/0/buckets/test/heartbeat", data) for _ in range(20)]
    assert results[0] is True
    assert results[-1] is False

    # Once space is available again, writes succeed
    putter.execute("PRAGMA max_page_count=1073741823")  # type: ignore
    assert rq.add_request("/api/0/buckets/test/heartbeat", data) is True


def _http_error(status_code: int) -> requests.exceptions.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.exceptions.HTTPError(response=response)


class FlakyClient(MockClient):
    """Client whose _post raises the given exception until cleared."""

    def __init__(self, exc):
        super().__init__()
        self.exc = exc
        self.post_calls = 0

    def _post(self, *args, **kwargs):
        self.post_calls += 1
        if self.exc:
            raise self.exc
        return requests.Response()


def _fresh_queue(client, tmp_path) -> RequestQueue:
    """Create a RequestQueue backed by an isolated, empty on-disk queue."""
    return RequestQueue(client, persistqueue_path=str(tmp_path / "queue"))  # type: ignore


def _drain(rq) -> None:
    """Dispatch until the queue is empty (only for clients that succeed)."""
    while rq._get_next_batch():
        rq._dispatch_request()


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_dispatch_retries_transient_server_errors(status_code, tmp_path):
    """
    Transient server-side errors (e.g. 503 from aw-server's heartbeat-lock
    timeout) must keep the request in the queue for a later retry, then
    dispatch it once the server recovers.

    Also guards against the Response.__bool__ pitfall: `if e.response` is
    False for any error status, which used to send every HTTP error down the
    "not retrying" path (dropping the request permanently).
    """
    client = FlakyClient(_http_error(status_code))
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    rq.add_request("buckets/test/heartbeat?pulsetime=10", {"label": "test"})
    rq._dispatch_request()

    assert client.post_calls == 1
    assert rq._get_next() is not None  # still queued

    client.exc = None  # server recovered
    rq._dispatch_request()

    assert client.post_calls == 2
    assert rq._get_next() is None  # delivered and popped


def test_dispatch_drops_client_errors(tmp_path):
    """A bad payload (HTTP 400) fails forever and must not block the queue."""
    client = FlakyClient(_http_error(400))
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    rq.add_request("buckets/test/heartbeat?pulsetime=10", {"label": "bad"})
    rq._dispatch_request()

    assert client.post_calls == 1
    assert rq._get_next() is None  # dropped


def test_dispatch_keeps_queue_on_connection_error(tmp_path):
    """
    A connection error mid-dispatch (server died after connect) must keep the
    request queued and mark the queue disconnected, so the run loop goes back
    to reconnecting instead of draining the queue into the void.
    """
    client = FlakyClient(requests.exceptions.ConnectionError())
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    rq.add_request("buckets/test/heartbeat?pulsetime=10", {"label": "test"})
    rq._dispatch_request()

    assert rq._get_next() is not None  # still queued
    assert rq.connected is False


def test_retry_delay_honors_retry_after():
    from aw_client.client import _retry_delay, RETRY_DELAY_DEFAULT, RETRY_DELAY_MAX

    def resp(retry_after=None):
        r = requests.Response()
        r.status_code = 429
        if retry_after is not None:
            r.headers["Retry-After"] = retry_after
        return r

    assert _retry_delay(resp()) == RETRY_DELAY_DEFAULT  # absent
    assert _retry_delay(resp("2")) == 2.0  # delta-seconds
    assert _retry_delay(resp("9999")) == RETRY_DELAY_MAX  # capped
    assert _retry_delay(resp("0")) == RETRY_DELAY_DEFAULT  # floored
    # HTTP-date form is not parsed, falls back to default
    assert _retry_delay(resp("Wed, 21 Oct 2026 07:28:00 GMT")) == RETRY_DELAY_DEFAULT


def test_transient_ack_error_does_not_kill_queue_thread(tmp_path):
    """A delivered heartbeat must be acked locally without another HTTP request."""
    operations = []

    class RecordingClient(MockClient):
        def _post(self, endpoint, data):
            operation = ("post", data["n"])
            if operation in operations:
                # The server becomes unavailable for an already-delivered heartbeat.
                raise _http_error(429)
            operations.append(operation)
            return requests.Response()

    rq = _fresh_queue(RecordingClient(), tmp_path)
    rq.connected = True

    real_task_done = rq._persistqueue.task_done
    failures = [sqlite3.OperationalError("disk I/O error")]

    def flaky_task_done():
        assert [request.data["n"] for request in rq._current_batch] == [1, 2]
        if failures:
            operations.append(("ack_failed", (1, 2)))
            raise failures.pop()
        real_task_done()
        operations.append(("acked", (1, 2)))

    rq._persistqueue.task_done = flaky_task_done  # type: ignore
    rq.add_request("/api/0/buckets/test/heartbeat", {"n": 1})
    rq.add_request("/api/0/buckets/test/heartbeat", {"n": 2})
    rq.start()
    try:
        assert rq.wait_for_queue_empty(timeout=5)
        assert rq.is_alive()
        assert operations == [
            ("post", 1),
            ("post", 2),
            ("ack_failed", (1, 2)),
            ("acked", (1, 2)),
        ]
    finally:
        rq.stop()
        rq.join(timeout=2)


@pytest.mark.parametrize("error_type", [OSError, sqlite3.OperationalError])
def test_ack_retry_stops_without_losing_persisted_request(tmp_path, error_type):
    """Shutdown interrupts a sustained local ack failure and keeps the request."""
    retry_wait_entered = threading.Event()
    client = FlakyClient(None)
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    real_wait = rq.wait

    def observed_wait(seconds):
        assert seconds == 1
        retry_wait_entered.set()
        # A long deadline makes an uninterruptible retry fail decisively.
        return real_wait(10)

    rq.wait = observed_wait  # type: ignore[method-assign]

    def failing_task_done():
        raise error_type("disk unavailable")

    rq._persistqueue.task_done = failing_task_done  # type: ignore
    rq.add_request("/api/0/buckets/test/heartbeat", {"n": 1})
    rq.start()
    try:
        assert retry_wait_entered.wait(timeout=2)
    finally:
        rq.stop()
        rq.join(timeout=2)

    assert not rq.is_alive()
    assert client.post_calls == 1
    assert rq._batch_in_flight
    assert [request.data for request in rq._current_batch] == [{"n": 1}]
    restarted = _fresh_queue(client, tmp_path)
    request = restarted._get_next()
    assert request is not None
    assert request.data == {"n": 1}


def test_ack_failure_warns_once(caplog, tmp_path):
    """A sustained local ack failure warns once, not once per retry."""
    client = MockClient()
    rq = _fresh_queue(client, tmp_path)
    rq.add_request("/api/0/buckets/test/heartbeat", {"n": 1})
    assert rq._get_next_batch()

    attempts = 0

    def failing_task_done():
        raise sqlite3.OperationalError("database is locked")

    def stop_after_three_retries(seconds):
        nonlocal attempts
        assert seconds == 1
        attempts += 1
        return attempts >= 3

    rq._persistqueue.task_done = failing_task_done  # type: ignore
    rq.wait = stop_after_three_retries  # type: ignore[method-assign]

    with caplog.at_level(DEBUG, logger="aw_client.client"):
        rq._task_done()

    warnings = [r for r in caplog.records if "will retry" in r.message]
    debug = [r for r in caplog.records if "(still failing)" in r.message]
    assert len(warnings) == 1
    assert len(debug) == 2
    assert rq._current_batch
    assert rq._batch_in_flight


def test_ack_recovery_is_logged_once(caplog, tmp_path):
    """A recovered local ack logs the success once and clears the current request."""
    client = MockClient()
    rq = _fresh_queue(client, tmp_path)
    rq.add_request("/api/0/buckets/test/heartbeat", {"n": 1})
    assert rq._get_next_batch()

    calls = 0

    def flaky_task_done():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise sqlite3.OperationalError("database is locked")

    rq._persistqueue.task_done = flaky_task_done  # type: ignore
    rq.wait = lambda seconds: False  # type: ignore[method-assign]

    with caplog.at_level(DEBUG, logger="aw_client.client"):
        rq._task_done()

    recovered = [r for r in caplog.records if "succeeded again" in r.message]
    assert len(recovered) == 1
    assert not rq._current_batch
    assert not rq._batch_in_flight


def test_shutdown_during_successful_send_still_acknowledges(tmp_path):
    class StoppingClient(MockClient):
        def _post(self, endpoint, data):
            rq.stop()
            return requests.Response()

    rq = _fresh_queue(StoppingClient(), tmp_path)
    rq.connected = True
    rq.add_request("/api/0/buckets/test/heartbeat", {"n": 1})
    rq._dispatch_request()
    assert rq.should_stop()
    assert not rq._current_batch
    assert not rq._batch_in_flight
    restarted = _fresh_queue(MockClient(), tmp_path)
    assert restarted._get_next() is None


class RecordingClient(MockClient):
    """Client that records every (endpoint, data) posted to it."""

    def __init__(self):
        super().__init__()
        self.posts = []
        self.post_calls = 0

    def _post(self, endpoint, data, **kwargs):
        self.posts.append((endpoint, data))
        self.post_calls += 1
        return requests.Response()


def test_get_next_batch_publishes_rows_before_finishing(tmp_path, monkeypatch):
    """
    wait_for_queue_empty() reads _current_batch and qsize() from another
    thread. Rows popped from the queue must be visible through _current_batch
    before the pop loop finishes; otherwise a waiter can observe qsize() == 0
    with an empty _current_batch while a full batch sits only in a local
    variable and conclude the queue was flushed.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    for i in range(3):
        rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(i * 10))

    real_get = rq._persistqueue.get
    calls = {"n": 0}

    def flaky_get(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("interrupt mid-batch")
        return real_get(*args, **kwargs)

    monkeypatch.setattr(rq._persistqueue, "get", flaky_get)

    with pytest.raises(RuntimeError):
        rq._get_next_batch()

    # The batch is flagged in flight from before the first get(), so a
    # concurrent waiter does not treat the pop gap as an empty queue.
    assert rq._batch_in_flight is True
    # The first popped row is already visible to a concurrent waiter.
    assert len(rq._current_batch) == 1


def test_get_next_batch_clears_in_flight_when_pop_fails_before_first_row(
    tmp_path, monkeypatch
):
    """
    If the very first get() raises a non-Empty error, no row was popped. The
    in-flight flag must not stay set, or wait_for_queue_empty() would wait
    forever on a queue that is actually empty.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)

    def failing_get(*args, **kwargs):
        raise RuntimeError("sqlite failure")

    monkeypatch.setattr(rq._persistqueue, "get", failing_get)

    with pytest.raises(RuntimeError):
        rq._get_next_batch()

    assert rq._batch_in_flight is False
    assert rq._current_batch == []
    assert rq.wait_for_queue_empty(timeout=0) is True


def test_dispatch_survives_heartbeat_merge_error(tmp_path, monkeypatch):
    """A heartbeat_merge exception must not kill the queue thread.

    Event() can accept a payload whose data/timestamp is still incompatible
    with merge arithmetic. That must fall back to sending the event
    separately, not abort coalescing and strand later heartbeats.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True
    rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(0))
    rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(10))

    def boom(*args, **kwargs):
        raise TypeError("incompatible event data")

    monkeypatch.setattr("aw_client.client.heartbeat_merge", boom)

    _drain(rq)

    # Both heartbeats are delivered (unmerged) and the queue is drained.
    assert client.post_calls == 2
    assert rq._get_next() is None


def test_dispatch_merges_consecutive_queued_heartbeats(tmp_path):
    """
    A long offline backlog of heartbeats for one bucket must collapse into a
    handful of requests instead of one per heartbeat, without losing data
    (issue #32 / #7).
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    n = 200
    for i in range(n):
        rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(i * 10))

    rq._dispatch_request()

    assert (
        client.post_calls == 1
    ), "mergeable heartbeats should collapse into one request"
    assert rq._get_next() is None, "the queue should be fully drained"
    endpoint, data = client.posts[0]
    assert endpoint == "buckets/test/heartbeat?pulsetime=10"
    # No data loss: the merged event spans the whole queued range.
    assert data["duration"] == pytest.approx(n * 10)
    assert data["data"] == {"status": "not-afk"}


def test_dispatch_does_not_merge_heartbeats_with_different_data(tmp_path):
    """Heartbeats whose data differs must each be sent, in order."""
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    for i in range(5):
        rq.add_request(
            "buckets/test/heartbeat?pulsetime=10",
            _heartbeat(i * 10, data={"title": f"window-{i}"}),
        )

    _drain(rq)

    assert client.post_calls == 5
    assert [d["data"]["title"] for _, d in client.posts] == [
        f"window-{i}" for i in range(5)
    ]
    assert rq._get_next() is None


def test_dispatch_batches_across_buckets(tmp_path):
    """Interleaved buckets are grouped, so each bucket drains in one request."""
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    for i in range(50):
        rq.add_request("buckets/afk/heartbeat?pulsetime=10", _heartbeat(i * 10))
        rq.add_request(
            "buckets/window/heartbeat?pulsetime=10",
            _heartbeat(i * 10, data={"title": "same"}),
        )

    _drain(rq)

    assert client.post_calls == 2
    assert sorted(endpoint for endpoint, _ in client.posts) == [
        "buckets/afk/heartbeat?pulsetime=10",
        "buckets/window/heartbeat?pulsetime=10",
    ]
    assert rq._get_next() is None


def test_dispatch_retry_keeps_whole_batch_then_merges(tmp_path):
    """A transient error retains the whole batch; the retry merges it."""
    client = FlakyClient(_http_error(503))
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    n = 50
    for i in range(n):
        rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(i * 10))

    rq._dispatch_request()

    assert client.post_calls == 1
    assert rq._get_next() is not None  # batch retained

    client.exc = None  # server recovered
    rq._dispatch_request()

    assert client.post_calls == 2  # one merged request on retry
    assert rq._get_next() is None


def test_dispatch_drops_bad_request_but_keeps_the_rest(tmp_path):
    """
    A non-retryable error (HTTP 400) drops only that request; the rest of the
    batch must still be dispatched and the queue fully drained.
    """

    class SelectiveFailClient(RecordingClient):
        def _post(self, endpoint, data, **kwargs):
            self.post_calls += 1
            if "bad" in endpoint:
                raise _http_error(400)
            self.posts.append((endpoint, data))
            return requests.Response()

    client = SelectiveFailClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    rq.add_request("buckets/bad/heartbeat?pulsetime=10", _heartbeat(0))
    rq.add_request("buckets/good/heartbeat?pulsetime=10", _heartbeat(0, data={"k": 1}))

    _drain(rq)

    assert client.post_calls == 2
    assert [endpoint for endpoint, _ in client.posts] == [
        "buckets/good/heartbeat?pulsetime=10"
    ]
    assert rq._get_next() is None


def test_dispatch_drains_10k_heartbeats_in_batches(tmp_path):
    """
    A large offline backlog (10k mergeable heartbeats) must drain with one
    request per batch, quickly and without losing data.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    n = 10_000
    for i in range(n):
        rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(i * 10))

    while rq._get_next_batch():
        rq._dispatch_request()

    # Every batch merges to a single heartbeat request.
    assert client.post_calls == n // rq.BATCH_SIZE
    assert rq._get_next() is None
    # No data loss: the merged events across all batches still cover the whole
    # queued range, not just the first request.
    total = sum(data["duration"] for _, data in client.posts)
    assert total == pytest.approx(n * 10)
    assert all(data["data"] == {"status": "not-afk"} for _, data in client.posts)
    # ...and they tile it contiguously: the first starts at the first queued
    # heartbeat, each starts where the previous ended, the last ends at the end.
    expected_start = _BASE
    for _, data in client.posts:
        start = datetime.fromisoformat(str(data["timestamp"]))
        assert start == expected_start
        expected_start = start + timedelta(seconds=data["duration"])
    assert expected_start == _BASE + timedelta(seconds=n * 10)


def test_dispatch_preserves_order_when_pulsetimes_differ(tmp_path):
    """
    Heartbeats for one bucket with different pulsetimes must not be reordered
    (grouping by endpoint alone would merge/reorder across the intervening
    one and change the server-side timeline).
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(0))
    rq.add_request("buckets/test/heartbeat?pulsetime=20", _heartbeat(10))
    rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(20))

    _drain(rq)

    assert [endpoint for endpoint, _ in client.posts] == [
        "buckets/test/heartbeat?pulsetime=10",
        "buckets/test/heartbeat?pulsetime=20",
        "buckets/test/heartbeat?pulsetime=10",
    ]
    assert rq._get_next() is None


def test_dispatch_handles_malformed_pulsetime_without_crashing(tmp_path):
    """A malformed pulsetime must not raise inside coalescing: the request is
    sent verbatim and the rest of the queue still drains."""
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    rq.add_request("buckets/test/heartbeat?pulsetime=1..2", _heartbeat(0))
    rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(0, data={"k": 1}))

    _drain(rq)

    assert client.post_calls == 2
    assert rq._get_next() is None


def test_partial_retry_does_not_replay_delivered_requests(tmp_path):
    """
    If an earlier request in a batch is delivered and a later one hits a
    transient error, the retry must resume at the failed request instead of
    replaying the whole batch.
    """

    class FailSecondClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def _post(self, endpoint, data, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise _http_error(503)
            return super()._post(endpoint, data, **kwargs)

    client = FailSecondClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    # Different data, so these are two separate (non-mergeable) requests.
    rq.add_request(
        "buckets/test/heartbeat?pulsetime=10", _heartbeat(0, data={"title": "a"})
    )
    rq.add_request(
        "buckets/test/heartbeat?pulsetime=10", _heartbeat(10, data={"title": "b"})
    )

    rq._dispatch_request()  # a -> delivered
    rq._dispatch_request()  # b -> 503, stays
    rq._dispatch_request()  # b -> delivered

    assert client.calls == 3, "the failed request should be retried, not the batch"
    assert client.post_calls == 2
    assert [d["data"]["title"] for _, d in client.posts] == ["a", "b"]
    assert rq._get_next() is None


def test_permanent_error_on_merged_request_retries_originals(tmp_path):
    """
    A merged request that the server rejects with a permanent error must not
    drop every heartbeat it folded in. It is split back into its originals and
    they are dispatched individually, so only a genuinely bad heartbeat is lost.
    """

    class RejectMergedClient(RecordingClient):
        def _post(self, endpoint, data, **kwargs):
            if data.get("duration", 0) > 10:
                # The coalesced event spans more than one heartbeat.
                self.post_calls += 1
                raise _http_error(400)
            return super()._post(endpoint, data, **kwargs)

    client = RejectMergedClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True
    for i in range(3):
        rq.add_request("buckets/test/heartbeat?pulsetime=10", _heartbeat(i * 10))

    _drain(rq)

    # One rejected merged request, then the three originals delivered singly.
    assert client.post_calls == 4
    assert len(client.posts) == 3
    assert rq._get_next() is None


@pytest.mark.parametrize("pulsetime", ["1e-05", "1E+1", "1..2", "1e999"])
def test_dispatch_preserves_order_around_unusual_pulsetimes(tmp_path, pulsetime):
    """Parsing failure must not split one bucket into reordered groups."""
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    endpoints = [
        "buckets/test/heartbeat?pulsetime=10",
        f"buckets/test/heartbeat?pulsetime={pulsetime}",
        "buckets/test/heartbeat?pulsetime=10",
    ]
    for i, endpoint in enumerate(endpoints):
        rq.add_request(endpoint, _heartbeat(i * 10))

    _drain(rq)

    assert [endpoint for endpoint, _ in client.posts] == endpoints
    assert [data["timestamp"] for _, data in client.posts] == [
        _heartbeat(i * 10)["timestamp"] for i in range(3)
    ]
    assert rq.wait_for_queue_empty(timeout=0)


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"timestamp": "not-a-timestamp"},
        {"timestamp": 123},
        {"duration": float("nan")},
        {"duration": float("inf")},
    ],
)
def test_dispatch_invalid_event_does_not_block_later_heartbeats(
    tmp_path, invalid_fields
):
    """Bad event values go to dispatch unchanged instead of killing coalescing."""
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    endpoint = "buckets/test/heartbeat?pulsetime=10"
    invalid = dict(_heartbeat(10), **invalid_fields)
    payloads = [_heartbeat(0), invalid, _heartbeat(20)]
    for payload in payloads:
        rq.add_request(endpoint, payload)

    _drain(rq)

    assert len(client.posts) == 3
    assert client.posts[1][0] == endpoint
    assert json.dumps(client.posts[1][1], sort_keys=True) == json.dumps(
        invalid, sort_keys=True
    )
    for index in (0, 2):
        assert all(
            client.posts[index][1][key] == value
            for key, value in payloads[index].items()
        )
    assert rq.wait_for_queue_empty(timeout=0)


def test_stop_mid_batch_does_not_replay_delivered_requests(tmp_path):
    """
    A graceful stop between two requests of a batch must not resend the ones
    already delivered. Popped rows are only deleted by task_done(), which
    deletes the whole popped prefix, so the undelivered requests have to be
    put back before the batch is acknowledged; otherwise the next RequestQueue
    opened on the same path re-reads the entire batch.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    # Different data, so each heartbeat is its own coalesced request.
    for i in range(4):
        rq.add_request(
            "buckets/test/heartbeat?pulsetime=10",
            _heartbeat(i * 10, data={"title": f"window-{i}"}),
        )

    rq._dispatch_request()  # window-0 delivered
    rq._dispatch_request()  # window-1 delivered
    assert client.post_calls == 2

    # The run loop observes stop() between requests and exits.
    rq.stop()
    rq._requeue_undispatched()

    # Reopen the persistent queue the way disconnect() does.
    reopened = persistqueue.FIFOSQLiteQueue(
        rq.persistqueue_path, multithreading=True, auto_commit=False
    )
    remaining = []
    while True:
        try:
            remaining.append(reopened.get(block=False))
        except persistqueue.exceptions.Empty:
            break

    assert [r.data["data"]["title"] for r in remaining] == ["window-2", "window-3"]


def test_stop_mid_batch_keeps_undelivered_before_newer_requests(tmp_path):
    """
    Undelivered rows of a stopped batch must stay ahead of heartbeats queued
    while that batch was in flight. Re-putting them at the tail assigns fresh,
    higher keys, so they would be sent after the newer heartbeats - breaking
    per-bucket order across a restart and turning the older ones into
    duplicate events on the server.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True

    # Different data, so each heartbeat is its own coalesced request.
    for i in range(4):
        rq.add_request(
            "buckets/test/heartbeat?pulsetime=10",
            _heartbeat(i * 10, data={"title": f"window-{i}"}),
        )

    rq._dispatch_request()  # window-0 delivered
    rq._dispatch_request()  # window-1 delivered
    assert client.post_calls == 2

    # A newer heartbeat is queued while the batch is still in flight.
    rq.add_request(
        "buckets/test/heartbeat?pulsetime=10",
        _heartbeat(40, data={"title": "window-4"}),
    )

    rq.stop()
    rq._requeue_undispatched()

    reopened = persistqueue.FIFOSQLiteQueue(
        rq.persistqueue_path, multithreading=True, auto_commit=False
    )
    remaining = []
    while True:
        try:
            remaining.append(reopened.get(block=False))
        except persistqueue.exceptions.Empty:
            break

    # The undelivered older heartbeats must precede the newer one, and the
    # delivered ones must not be replayed.
    assert [r.data["data"]["title"] for r in remaining] == [
        "window-2",
        "window-3",
        "window-4",
    ]


def test_task_done_commits_before_clearing_in_flight(tmp_path):
    """
    wait_for_queue_empty() must not see an empty queue while the popped rows
    are still uncommitted: _task_done() has to call persistqueue.task_done()
    before it clears the in-memory batch markers.
    """
    client = RecordingClient()
    rq = _fresh_queue(client, tmp_path)
    rq.connected = True
    rq.add_request(
        "buckets/test/heartbeat?pulsetime=10", _heartbeat(0, data={"title": "a"})
    )
    rq._get_next_batch()

    seen: dict = {}
    original = rq._persistqueue.task_done

    def spy():
        seen["in_flight"] = rq._batch_in_flight
        seen["batch"] = list(rq._current_batch)
        original()

    rq._persistqueue.task_done = spy  # type: ignore[method-assign]
    rq._task_done()

    assert seen["in_flight"] is True
    assert seen["batch"], "the batch must still be visible while the delete commits"
    assert rq._get_next() is None
