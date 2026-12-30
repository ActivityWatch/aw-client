#!/usr/bin/env python3
import logging
import time
import warnings
from random import random
from datetime import datetime, timedelta, timezone
from requests.exceptions import HTTPError, ReadTimeout
from requests.exceptions import ConnectionError as RequestsConnectionError

import pytest
import tomlkit

from aw_core.models import Event
from aw_client import ActivityWatchClient
from aw_client import client as client_module
from aw_client.config import default_config


@pytest.fixture(autouse=True)
def _shipped_config(request, monkeypatch):
    """Use the shipped defaults, not the developer's own aw-client.toml.

    test_full talks to a real server, so it keeps the configured address.
    """
    if request.node.name != "test_full":
        monkeypatch.setattr(
            client_module, "load_config", lambda: tomlkit.parse(default_config)
        )


def create_unique_event():
    return Event(
        timestamp=datetime.now(timezone.utc),
        duration=timedelta(),
        data={"label": str(random())},
    )


def test_full():
    now = datetime.now(timezone.utc)

    client_name = "aw-test-client"
    bucket_name = "test-bucket"
    bucket_etype = "test"

    # Test context manager
    with ActivityWatchClient(client_name, testing=True) as client:
        time.sleep(1)

        # Check that client name is set correctly
        assert client.client_name == client_name

        # Delete bucket before creating it, and handle error if it doesn't already exist
        try:
            client.delete_bucket(bucket_name)
        except HTTPError:
            pass

        # Create bucket
        client.create_bucket(bucket_name, bucket_etype)

        # Check bucket
        buckets = client.get_buckets()
        assert bucket_name in buckets
        assert bucket_name == buckets[bucket_name]["id"]
        assert bucket_etype == buckets[bucket_name]["type"]

        # Insert events
        e1 = create_unique_event()
        e2 = create_unique_event()
        e3 = create_unique_event()
        events = [e1, e2, e3]
        client.insert_events(bucket_name, events)

        # Get events
        fetched_events = client.get_events(bucket_name, limit=len(events))

        # Assert events
        # Compare as sets: events created in the same millisecond share a
        # timestamp, so the server's tie order is unspecified.
        def key(e):
            return (e.timestamp, e.duration, e.data["label"])

        assert sorted(map(key, fetched_events)) == sorted(map(key, events))

        # Check eventcount
        eventcount = client.get_eventcount(bucket_name)
        assert eventcount == len(events)

        result = client.query(
            f'RETURN = query_bucket("{bucket_name}");',
            timeperiods=[(now - timedelta(hours=1), now + timedelta(hours=1))],
        )
        assert len(result) == 1
        assert len(result[0]) == 3

        # Get single event
        e = client.get_event(bucket_name, fetched_events[1].id)
        assert e.id == fetched_events[1].id

        # Delete single event
        client.delete_event(bucket_name, fetched_events[1].id)
        assert client.get_event(bucket_name, fetched_events[1].id) is None

        # Test exception raising
        with pytest.raises(ValueError):
            # timeperiod end time does not have a timezone set
            result = client.query(
                f'RETURN = query_bucket("{bucket_name}");',
                timeperiods=[(now - timedelta(hours=1), datetime.now())],
            )

        # Create and delete an event: check that it no longer exists
        e_del = create_unique_event()
        client.insert_event(bucket_name, e_del)
        fetched_events = client.get_events(bucket_name)
        assert (e_del.timestamp, e_del.duration, e_del.data) in [
            (e.timestamp, e.duration, e.data) for e in fetched_events
        ]

        e_del_fetched = [e for e in fetched_events if e.data == e_del.data][0]
        client.delete_event(bucket_name, e_del_fetched.id)
        fetched_events = client.get_events(bucket_name)
        assert (e_del.timestamp, e_del.duration, e_del.data) not in [
            (e.timestamp, e.duration, e.data) for e in fetched_events
        ]

        # Delete bucket
        client.delete_bucket(bucket_name)


def test_queued_usage_warns_once_before_connect():
    client = ActivityWatchClient(f"aw-test-client-{random()}", testing=True)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        client.create_bucket("test-bucket", "test", queued=True)
        client.heartbeat(
            "test-bucket",
            create_unique_event(),
            pulsetime=1,
            queued=True,
        )

    queue_warnings = [
        warning
        for warning in caught
        if "connect()" in str(warning.message) or "with client:" in str(warning.message)
    ]
    assert len(queue_warnings) == 1


def _event(seconds: int, data: dict) -> Event:
    return Event(
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc)
        + timedelta(seconds=seconds),
        data=data,
    )


def _client_with_flaky_queue(results):
    """Client whose queue write returns the given results in order, recording calls."""
    client = ActivityWatchClient(f"aw-test-client-{random()}", testing=True)
    client._warned_queue_before_connect = True
    sent = []

    def add_request(endpoint, data):
        ok = results.pop(0)
        if ok:
            sent.append(data)
        return ok

    client.request_queue.add_request = add_request  # type: ignore
    return client, sent


def test_queued_heartbeat_keeps_merged_interval_when_queue_write_fails():
    client, sent = _client_with_flaky_queue([False, True])
    for t in (0, 1, 2):
        client.heartbeat(
            "b", _event(t, {"a": 1}), pulsetime=10, queued=True, commit_interval=0.5
        )

    # The failed commit at t=1 is not lost: the retry at t=2 covers it.
    assert len(sent) == 1
    assert sent[0]["timestamp"].startswith("2026-01-01T00:00:00")
    assert sent[0]["duration"] == 2


def test_queued_heartbeat_keeps_unmerged_events_when_queue_write_fails():
    client, sent = _client_with_flaky_queue([False, True, True])
    client.heartbeat("b", _event(0, {"a": 1}), pulsetime=10, queued=True)
    client.heartbeat("b", _event(1, {"a": 2}), pulsetime=10, queued=True)
    client.heartbeat("b", _event(2, {"a": 3}), pulsetime=10, queued=True)

    # Neither the event whose write failed nor the one that arrived with it is
    # lost, and the retried event is queued first.
    assert [d["data"] for d in sent] == [{"a": 1}, {"a": 2}]


def test_queued_heartbeat_retries_unqueued_events_before_newer_ones():
    client, sent = _client_with_flaky_queue([False, False, True, True, True])
    for t, a in enumerate((1, 2, 3, 4)):
        client.heartbeat("b", _event(t, {"a": a}), pulsetime=10, queued=True)

    assert [d["data"] for d in sent] == [{"a": 1}, {"a": 2}, {"a": 3}]


def test_unqueued_heartbeats_are_bounded(monkeypatch, caplog):
    monkeypatch.setattr(client_module, "_MAX_UNQUEUED_HEARTBEATS", 2)
    client, sent = _client_with_flaky_queue([False] * 4 + [True] * 3)
    with caplog.at_level(logging.WARNING):
        for t in range(6):
            client.heartbeat("b", _event(t, {"a": t}), pulsetime=10, queued=True)

    # Only the newest unqueued heartbeats are kept; the oldest ones are dropped.
    assert [d["data"] for d in sent] == [{"a": 2}, {"a": 3}, {"a": 4}]
    # The first eviction warns once, and the drop count is reported on recovery.
    assert sum("buffer for b is full" in m for m in caplog.messages) == 1
    assert (
        "Dropped 2 heartbeats for b while the queue was unwritable" in caplog.messages
    )


class FakeClock:
    """Stands in for time.monotonic/sleep so wait_for_start tests run instantly."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _client_with_server_starting_at(monkeypatch, start_at):
    clock = FakeClock()
    monkeypatch.setattr(client_module, "monotonic", clock.monotonic)
    monkeypatch.setattr(client_module, "sleep", clock.sleep)

    client = ActivityWatchClient("aw-test-client", testing=True)
    attempts = []

    def fake_get_info(timeout=None):
        attempts.append(clock.now)
        if clock.now < start_at:
            raise RequestsConnectionError("server not up yet")
        return {"hostname": "test-host"}

    monkeypatch.setattr(client, "get_info", fake_get_info)
    return client, clock, attempts


@pytest.mark.parametrize("start_at", [5, 7, 9])
def test_wait_for_start_connects_when_server_starts_within_timeout(
    monkeypatch, start_at
):
    # Regression test for #132: the old backoff slept past the deadline and
    # gave up without a final attempt, so servers starting at ~6.3-10s failed.
    client, clock, _ = _client_with_server_starting_at(monkeypatch, start_at)
    client.wait_for_start(timeout=10)
    assert start_at <= clock.now < start_at + 1


def test_wait_for_start_raises_at_timeout(monkeypatch):
    client, clock, attempts = _client_with_server_starting_at(monkeypatch, 11)
    with pytest.raises(Exception, match="did not start in time"):
        client.wait_for_start(timeout=10)
    # Never sleeps past the deadline; the last probe runs at the deadline itself
    # (aw-client#132) and is bounded by the 0.1 s floor.
    assert clock.now == pytest.approx(10)
    assert attempts[-1] == pytest.approx(10, abs=1e-6)
    assert attempts[-2] < 10


def _http_error(status):
    from requests import Response

    response = Response()
    response.status_code = status
    return HTTPError(f"{status} error", response=response)


@pytest.mark.parametrize("status", [502, 503, 504])
def test_wait_for_start_retries_proxy_errors_while_backend_starts(monkeypatch, status):
    """aw-client#172: a reverse proxy answers 502/503 until the backend is up."""
    clock = FakeClock()
    monkeypatch.setattr(client_module, "monotonic", clock.monotonic)
    monkeypatch.setattr(client_module, "sleep", clock.sleep)
    client = ActivityWatchClient("aw-test-client", testing=True)

    def fake_get_info(timeout=None):
        if clock.now < 5:
            raise _http_error(status)
        return {"hostname": "test-host"}

    monkeypatch.setattr(client, "get_info", fake_get_info)
    client.wait_for_start(timeout=10)
    assert 5 <= clock.now < 6


def test_wait_for_start_does_not_retry_client_errors(monkeypatch):
    client = ActivityWatchClient("aw-test-client", testing=True)

    attempts = 0

    def fake_get_info(timeout=None):
        nonlocal attempts
        attempts += 1
        raise _http_error(404)

    monkeypatch.setattr(client, "get_info", fake_get_info)
    with pytest.raises(HTTPError):
        client.wait_for_start(timeout=10)
    assert attempts == 1


def test_wait_for_start_bounds_each_probe_by_the_time_left(monkeypatch):
    """A slow proxy response must not hold wait_for_start past its timeout."""

    clock = FakeClock()
    monkeypatch.setattr(client_module, "monotonic", clock.monotonic)
    monkeypatch.setattr(client_module, "sleep", clock.sleep)
    client = ActivityWatchClient("aw-test-client", testing=True)
    timeouts = []

    def fake_get_info(timeout=None):
        timeouts.append(timeout)
        remaining = 10 - clock.now
        assert timeout is not None
        # Each probe is bounded by the time left, but never below the 0.1 s
        # floor, which is also what the post-deadline probe gets (aw-client#132).
        assert timeout <= max(remaining, 0.1) + 1e-9
        clock.now += timeout  # the request hangs until its own timeout
        raise ReadTimeout("slow proxy")

    monkeypatch.setattr(client, "get_info", fake_get_info)
    with pytest.raises(Exception, match="did not start in time"):
        client.wait_for_start(timeout=10)
    assert clock.now <= 10.1 + 1e-9


def test_queued_heartbeat_commits_less_often_while_server_is_away():
    """Each commit is a queued request replayed later: fewer while disconnected."""
    client, sent = _client_with_flaky_queue([True] * 100)
    client.request_queue.connected = False
    for t in range(0, 56, 5):
        client.heartbeat("b", _event(t, {"a": 1}), pulsetime=10, queued=True)
    assert sent == []

    client.request_queue.connected = True
    client.heartbeat("b", _event(65, {"a": 1}), pulsetime=10, queued=True)
    # Back online the default applies again, and nothing held is lost.
    assert len(sent) == 1
    assert sent[0]["timestamp"].startswith("2026-01-01T00:00:00")
    assert sent[0]["duration"] == 65


def test_disconnect_queues_the_heartbeats_held_while_the_server_is_away():
    """The longer offline interval must not cost a shutdown what is held."""
    client, sent = _client_with_flaky_queue([True] * 5)
    client.request_queue.connected = False
    client.request_queue.stop = lambda: None  # type: ignore
    client.request_queue.join = lambda: None  # type: ignore
    for t in range(0, 56, 5):
        client.heartbeat("b", _event(t, {"a": 1}), pulsetime=10, queued=True)
    assert sent == []

    client.disconnect()

    assert len(sent) == 1
    assert sent[0]["duration"] == 55
    assert client.last_heartbeat == {}


def test_wait_for_start_last_probe_keeps_the_floor_when_a_sliver_remains(monkeypatch):
    """A sliver of budget must not hand the final probe a ~1 ms timeout.

    Backoff sleeps 0.1, 0.2 and 0.4 s, leaving 0.002 s of a 0.702 s budget. The
    probe used to get 0.001 s; a failed Requests call spends connect plus read
    (2 x timeout), so the budget ended and the call raised before the 0.1 s
    floor probe could detect a server that needs 50 ms to answer.
    """
    clock = FakeClock()
    monkeypatch.setattr(client_module, "monotonic", clock.monotonic)
    monkeypatch.setattr(client_module, "sleep", clock.sleep)
    client = ActivityWatchClient("aw-test-client", testing=True)
    seen = []

    def fake_get_info(timeout=None):
        seen.append(timeout)
        if len(seen) <= 3:
            raise RequestsConnectionError("server not up yet")
        if timeout < 0.05:  # server is up but needs 50 ms to answer
            clock.now += 2 * timeout  # connect + read, as Requests applies it
            raise ReadTimeout("timed out before the server answered")
        return {"hostname": "test-host"}

    monkeypatch.setattr(client, "get_info", fake_get_info)
    client.wait_for_start(timeout=0.702)
    assert len(seen) == 4
    assert seen[-1] >= 0.1 - 1e-9


def test_configured_commit_interval_is_kept_while_server_is_away(monkeypatch):
    """Only the shipped default gives way: commit_interval = 0 in config stays 0."""
    config = tomlkit.parse(default_config)
    config["client-testing"]["commit_interval"] = 0  # type: ignore[index]
    monkeypatch.setattr(client_module, "load_config", lambda: config)
    client, sent = _client_with_flaky_queue([True] * 10)
    client.request_queue.connected = False
    for t in range(4):
        client.heartbeat("b", _event(t, {"a": 1}), pulsetime=10, queued=True)

    assert len(sent) == 3


def test_queued_heartbeat_commit_interval_zero_commits_every_merge():
    """aw-client#172: commit_interval=0 is falsy and was replaced by the default."""
    client, sent = _client_with_flaky_queue([True] * 10)
    client.commit_interval = 10
    for t in range(4):
        client.heartbeat(
            "b", _event(t, {"a": 1}), pulsetime=10, queued=True, commit_interval=0
        )

    # Every merged heartbeat is committed exactly once instead of held in memory.
    assert len(sent) == 3


def test_commit_interval_assigned_after_construction_is_kept_while_server_is_away():
    """A watcher setting client.commit_interval = 0 later loses nothing on a kill."""
    client, sent = _client_with_flaky_queue([True] * 10)
    client.commit_interval = 0
    client.request_queue.connected = False
    for t in range(4):
        client.heartbeat("b", _event(t, {"a": 1}), pulsetime=10, queued=True)

    assert len(sent) == 3
