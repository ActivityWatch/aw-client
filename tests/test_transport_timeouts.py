"""Real socket/SQLite regressions; the test peer always has bounded cleanup."""

import socket
import threading
from contextlib import contextmanager
from typing import Any, Tuple

import pytest
import requests
import tomlkit

from aw_client import ActivityWatchClient
from aw_client import client as client_module
from aw_client.config import default_config


@pytest.fixture
def isolated_client(monkeypatch, tmp_path):
    monkeypatch.setattr(
        client_module, "load_config", lambda: tomlkit.parse(default_config)
    )
    monkeypatch.setattr(client_module, "SingleInstance", lambda name: name)
    monkeypatch.setattr(client_module, "get_data_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **kw: None
    )


@contextmanager
def silent_peer():
    """Accept a request but withhold all response bytes until released."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    received = threading.Event()
    release = threading.Event()

    def serve():
        while not release.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            with conn:
                conn.settimeout(0.1)
                try:
                    if conn.recv(65536):
                        received.set()
                except socket.timeout:
                    # A peer that sends nothing must not hold test cleanup.
                    pass
                release.wait(5)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1], received
    finally:
        release.set()
        thread.join(2)
        listener.close()
        assert not thread.is_alive()


def background_call(call):
    done = threading.Event()
    errors = []

    def run():
        try:
            call()
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, done, errors


def test_startup_deadline_bounds_silent_peer(isolated_client):
    with silent_peer() as (port, received):
        client = ActivityWatchClient("startup", host="127.0.0.1", port=port)
        thread, done, errors = background_call(
            lambda: client.wait_for_start(timeout=0.1)
        )
        try:
            assert received.wait(2), "test peer did not receive the startup request"
            assert done.wait(0.8), "startup remained blocked beyond its deadline"
            assert len(errors) == 1
            assert "did not start in time" in str(errors[0])
        finally:
            client.request_queue.stop()
    thread.join(2)


def test_disconnect_bounds_inflight_and_retains_sqlite_request(isolated_client):
    with silent_peer() as (port, received):
        client = ActivityWatchClient("shutdown", host="127.0.0.1", port=port)
        # Set the configurable policy after construction so the pre-fix test
        # reaches the actual unbounded request rather than a missing argument.
        client.request_timeout = 0.1
        queue = client.request_queue
        payload = {"timestamp": "2026-10-28T00:00:00Z", "duration": 1, "data": {"x": 1}}
        assert queue.add_request("buckets/test/heartbeat", payload)
        client.connect()
        assert received.wait(2), "queue did not send its persisted request"
        thread, done, errors = background_call(client.disconnect)
        try:
            assert done.wait(0.8), "disconnect remained blocked on an in-flight POST"
            assert not errors
            assert not queue.is_alive()
            # disconnect constructs a new queue against the same real database.
            pending = client.request_queue._get_next()
            assert pending is not None
            assert pending.data == payload
        finally:
            queue.stop()
    thread.join(2)
    queue.join(2)


def test_stop_before_worker_run_is_not_lost(isolated_client):
    client = ActivityWatchClient("early-stop")
    queue = client.request_queue
    entered = threading.Event()
    release = threading.Event()
    original_run = queue.run

    def delayed_run():
        entered.set()
        release.wait(2)
        original_run()

    queue.run = delayed_run  # type: ignore[method-assign]
    queue.start()
    assert entered.wait(2)
    queue.stop()
    release.set()
    try:
        queue.join(0.8)
        assert (
            not queue.is_alive()
        ), "run erased a stop requested during thread bootstrap"
    finally:
        queue.stop()
        queue.join(2)


@pytest.mark.parametrize("method", ["get", "post", "delete"])
def test_transport_timeout_default_and_override(isolated_client, monkeypatch, method):
    seen = []

    def reply(*args, **kwargs):
        seen.append(kwargs["timeout"])
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(client_module.req, method, reply)
    default_client = ActivityWatchClient("default-policy")
    client = ActivityWatchClient("policy", request_timeout=3)
    request = getattr(client, "_" + method)
    args: Tuple[Any, ...] = ("info", {}) if method == "post" else ("info",)
    request(*args)
    request(*args, timeout=60)
    request(*args, timeout=None)
    assert seen == [3, 60, 3]

    seen.clear()
    getattr(default_client, "_" + method)(*args)
    assert seen == [None], "without a policy, None has to go on meaning no limit"


@pytest.mark.parametrize("policy, expected", [(None, 10), (3, 3)])
def test_what_a_watcher_waits_for_is_limited(
    isolated_client, monkeypatch, policy, expected
):
    seen = []

    def reply(url, **kwargs):
        seen.append((url.split("/api/0/")[1], kwargs["timeout"]))
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(client_module.req, "get", reply)
    monkeypatch.setattr(client_module.req, "post", reply)
    client = ActivityWatchClient("watcher", request_timeout=policy)
    client.get_info()
    client.request_queue.register_bucket("test", "test")
    client.request_queue._create_buckets()
    client.request_queue.add_request("buckets/test/heartbeat", {"x": 1})
    client.request_queue._dispatch_request()
    assert seen == [
        ("info", expected),
        ("buckets/test", expected),
        ("buckets/test/heartbeat", expected),
    ]


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_reject_unbounded_or_invalid_policy(isolated_client, timeout):
    with pytest.raises(ValueError, match="finite and greater than zero"):
        ActivityWatchClient("invalid-policy", request_timeout=timeout)


@pytest.mark.parametrize(
    "operation", ["query", "export_all", "export_bucket", "import_bucket"]
)
def test_long_operation_override(isolated_client, monkeypatch, operation):
    seen = []

    def reply(*args, **kwargs):
        seen.append(kwargs["timeout"])
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(client_module.req, "get", reply)
    monkeypatch.setattr(client_module.req, "post", reply)
    client = ActivityWatchClient("long-operation")
    args: Tuple[Any, ...] = {
        "query": ("RETURN [];", []),
        "export_all": (),
        "export_bucket": ("test",),
        "import_bucket": ({"id": "test"},),
    }[operation]
    getattr(client, operation)(*args, timeout=120)
    assert seen == [120]


def test_startup_caps_each_attempt_to_remaining_budget(isolated_client, monkeypatch):
    now = [0.0]
    attempts = []
    monkeypatch.setattr(client_module, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        client_module, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    client = ActivityWatchClient("budget", request_timeout=2)

    def timeout_info(*, timeout):
        attempts.append((now[0], timeout))
        if now[0] < 1:
            assert 0 < timeout <= min(2, (1 - now[0]) / 2)
        else:
            # The final probe once the budget is spent is bounded by a floor.
            assert timeout == pytest.approx(min(2, 0.1))
        now[0] += timeout
        raise requests.ReadTimeout("silent peer")

    monkeypatch.setattr(client, "get_info", timeout_info)
    with pytest.raises(Exception, match="did not start in time"):
        client.wait_for_start(timeout=1)
    # The loop makes a final probe at the deadline (bounded by the 0.1 s floor)
    # before giving up, so the clock advances slightly past the budget.
    assert 1 <= now[0] <= 1.1 + 1e-9
    assert len(attempts) >= 2


def test_startup_detects_server_ready_in_final_backoff(isolated_client, monkeypatch):
    """A server that comes up during the last backoff sleep must still be probed.

    The loop's final attempt runs at the deadline (aw-client#132); without it a
    server that becomes ready inside the final interval would be reported as
    "did not start in time".
    """
    now = [0.0]
    attempts = []
    monkeypatch.setattr(client_module, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        client_module, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )
    client = ActivityWatchClient("late-ready", request_timeout=2)

    def info(*, timeout):
        attempts.append(now[0])
        now[0] += timeout
        # Ready only at the deadline, after the last backoff sleep.
        if now[0] >= 1.0:
            return {}
        raise requests.ReadTimeout("silent peer")

    monkeypatch.setattr(client, "get_info", info)
    client.wait_for_start(timeout=1)  # must not raise
    assert attempts[-1] >= 1.0


def test_disconnect_during_bucket_registration(isolated_client):
    with silent_peer() as (port, received):
        client = ActivityWatchClient(
            "bucket-shutdown", host="127.0.0.1", port=port, request_timeout=0.1
        )
        queue = client.request_queue
        queue.register_bucket("first", "test")
        queue.register_bucket("second", "test")
        client.connect()
        assert received.wait(2)
        thread, done, errors = background_call(client.disconnect)
        try:
            assert done.wait(0.8), "disconnect remained blocked creating buckets"
            assert not errors
            assert not queue.is_alive()
            assert not client.request_queue.is_alive()
            # The skipped bucket must still be created after reconnecting.
            assert [b.id for b in client.request_queue._registered_buckets] == [
                "first",
                "second",
            ]
        finally:
            queue.stop()
    thread.join(2)
    queue.join(2)


def test_stop_prevents_further_bucket_requests(isolated_client, monkeypatch):
    client = ActivityWatchClient("stop-buckets")
    queue = client.request_queue
    queue.register_bucket("first", "test")
    queue.register_bucket("second", "test")
    calls = []

    def create_bucket(bucket_id, event_type):
        calls.append(bucket_id)
        queue.stop()

    monkeypatch.setattr(client, "create_bucket", create_bucket)
    queue._create_buckets()
    assert calls == ["first"]


def test_cli_long_operation_policy(monkeypatch):
    from click.testing import CliRunner
    from aw_client.cli import main

    policies = []

    class Client:
        def __init__(self, **kwargs):
            policies.append(kwargs["request_timeout"])

        def get_buckets(self):
            return {}

    monkeypatch.setattr("aw_client.ActivityWatchClient", Client)
    result = CliRunner().invoke(main, ["--request-timeout", "120", "buckets"])
    assert result.exit_code == 0, result.output
    assert policies == [120]


def test_cli_rejects_non_finite_request_timeout(monkeypatch):
    from click.testing import CliRunner
    from aw_client.cli import main

    def _fail(**kwargs):  # pragma: no cover - must never be reached
        raise AssertionError("client should not be constructed")

    monkeypatch.setattr("aw_client.ActivityWatchClient", _fail)
    for bad in ("inf", "nan", "0", "-1"):
        result = CliRunner().invoke(main, ["--request-timeout", bad, "buckets"])
        assert result.exit_code == 2, (bad, result.output)
        assert "must be a finite number greater than zero" in result.output


class LegacyPostClient(ActivityWatchClient):
    """A subclass written before `_post` took a `timeout` keyword."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.posts = []

    def _post(self, endpoint, data, params=None):
        self.posts.append(endpoint)
        return requests.Response()


def test_legacy_post_override_creates_a_bucket(isolated_client):
    client = LegacyPostClient("legacy", testing=True)
    client.create_bucket("bucket", "test")
    assert client.posts == ["buckets/bucket"]


def test_legacy_post_override_still_delivers_queued_requests(isolated_client):
    client = LegacyPostClient("legacy", testing=True)
    queue = client.request_queue
    queue.add_request("buckets/bucket/heartbeat", {"a": 1})
    queue._dispatch_request()
    assert client.posts == ["buckets/bucket/heartbeat"]
    assert queue._persistqueue.qsize() == 0


class LegacyTransportClient(ActivityWatchClient):
    """A subclass whose `_get` and `_post` predate the `timeout` keyword."""

    def _response(self):
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    def _get(self, endpoint, params=None):
        return self._response()

    def _post(self, endpoint, data, params=None):
        return self._response()


@pytest.mark.parametrize(
    "call",
    [
        lambda client: client.get_info(),
        lambda client: client.wait_for_start(timeout=0),
        lambda client: client.export_all(),
        lambda client: client.export_bucket("bucket"),
        lambda client: client.import_bucket({"id": "bucket"}),
        lambda client: client.query("RETURN = 1;", []),
    ],
    ids=[
        "get_info",
        "wait_for_start",
        "export_all",
        "export_bucket",
        "import",
        "query",
    ],
)
def test_legacy_transport_overrides_keep_working(isolated_client, call):
    call(LegacyTransportClient("legacy", testing=True))


def test_a_limit_the_caller_asks_for_is_not_dropped(isolated_client):
    client = LegacyTransportClient("legacy", testing=True)
    with pytest.raises(TypeError, match="timeout"):
        client.query("RETURN = 1;", [], timeout=5)


def test_legacy_get_info_override_still_starts(isolated_client):
    class LegacyInfoClient(ActivityWatchClient):
        def get_info(self):  # type: ignore[override]
            return {}

    LegacyInfoClient("legacy", testing=True).wait_for_start(timeout=0)


def test_post_with_timeout_gets_the_watcher_limit(isolated_client, monkeypatch):
    client = ActivityWatchClient("limit", testing=True, request_timeout=3)
    seen = []
    monkeypatch.setattr(
        client, "_post", lambda endpoint, data, *, timeout: seen.append(timeout)
    )
    client.create_bucket("bucket", "test")
    assert seen == [3]


@pytest.mark.parametrize("budget", [0, -1])
def test_wait_for_start_with_no_budget_left_still_probes_once(
    isolated_client, monkeypatch, budget
):
    client = ActivityWatchClient("spent", testing=True)
    probes = []
    monkeypatch.setattr(client, "get_info", lambda *, timeout: probes.append(timeout))
    client.wait_for_start(timeout=budget)
    assert len(probes) == 1
