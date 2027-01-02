"""Run the README-listed example with synthetic events and a fixed local clock."""

import datetime as dt
import os
from pathlib import Path
import runpy
import socket
import time

import aw_client
from aw_core import Event
from aw_datastore import Datastore
from aw_datastore.storages import PeeweeStorage
from aw_query import query as run_query
import pytest

EXAMPLE = Path(__file__).parents[1] / "examples" / "time_spent_today.py"
REAL_DATETIME = dt.datetime


@pytest.fixture
def local_timezone(monkeypatch):
    tzset = getattr(time, "tzset", None)
    if tzset is None:
        pytest.skip("Changing the process local timezone requires time.tzset")
    original = os.environ.get("TZ")

    def set_timezone(name):
        monkeypatch.setenv("TZ", name)
        tzset()

    yield set_timezone
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    tzset()


HOST = socket.gethostname()
WINDOW, AFK = f"aw-watcher-window_{HOST}", f"aw-watcher-afk_{HOST}"


@pytest.fixture
def run_example(monkeypatch, capsys, tmp_path):
    """Runs the script and its query on a real datastore, which cuts events at the period's ends."""
    datastore = Datastore(
        lambda testing: PeeweeStorage(testing, filepath=str(tmp_path / "test.db"))
    )

    def run(now, afk, window=(), browsers=(), always_active=None):
        for bucket_id, bucket_type, hostname, events in [
            (AFK, "afkstatus", HOST, afk),
            (WINDOW, "currentwindow", HOST, window),
            *[(bid, "web.tab.current", host, ev) for bid, host, ev in browsers],
        ]:
            if events is not None:
                bucket = datastore.create_bucket(
                    bucket_id, bucket_type, "test", hostname
                )
                bucket.insert(list(events))
        periods = []

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        class Client:
            def __init__(self, name):
                pass

            def get_buckets(self):
                buckets = datastore.buckets()
                for bucket_id, bucket in buckets.items():
                    for event in datastore[bucket_id].get(limit=1):
                        end = event.timestamp + event.duration
                        bucket["last_updated"] = end.isoformat()
                return buckets

            def get_setting(self, key):
                assert key == "always_active_pattern"
                return always_active

            def query(self, query, timeperiods):
                periods.extend(timeperiods)
                with monkeypatch.context() as server:
                    server.setattr(dt, "datetime", REAL_DATETIME)
                    results = [
                        run_query("t", query, start, end, datastore)
                        for start, end in timeperiods
                    ]
                return [r.total_seconds() for r in results]

        with monkeypatch.context() as mp:
            mp.setattr(dt, "datetime", Clock)
            mp.setattr(aw_client, "ActivityWatchClient", Client)
            runpy.run_path(str(EXAMPLE), run_name="__main__")
        [period] = periods
        return capsys.readouterr().out.strip(), period

    return run


@pytest.mark.parametrize(
    "start,duration,status,expected",
    [
        ("2026-10-29T23:00:00Z", 7200, "not-afk", "1:00:00"),
        ("2026-10-30T11:00:00Z", 7200, "not-afk", "1:00:00"),
        ("2026-10-29T23:00:00Z", 14 * 3600, "not-afk", "12:00:00"),
        ("2026-10-29T22:00:00Z", 3600, "not-afk", "0:00:00"),
        ("2026-10-29T23:00:00Z", 3600, "not-afk", "0:00:00"),
        ("2026-10-30T12:00:00Z", 3600, "not-afk", "0:00:00"),
        ("2026-10-30T13:00:00Z", 3600, "not-afk", "0:00:00"),
        ("2026-10-30T08:00:00Z", 3600, "not-afk", "1:00:00"),
        ("2026-10-30T08:00:00Z", 3600, "afk", "0:00:00"),
        ("2026-10-30T08:00:00Z", 0, "not-afk", "0:00:00"),
        ("2026-10-30T08:00:00Z", -60, "not-afk", "0:00:00"),
    ],
)
def test_interval_clipping(
    run_example, local_timezone, start, duration, status, expected
):
    local_timezone("UTC")
    now = dt.datetime(2026, 10, 30, 12, tzinfo=dt.timezone.utc)
    event = Event(timestamp=start, duration=duration, data={"status": status})
    output, _ = run_example(now, [event])
    assert output == f"Total time spent on computer today: {expected}"


def test_empty_events(run_example, local_timezone):
    local_timezone("UTC")
    now = dt.datetime(2026, 10, 30, 12, tzinfo=dt.timezone.utc)
    output, _ = run_example(now, [])
    assert output == "Total time spent on computer today: 0:00:00"


@pytest.mark.parametrize(
    "noon,start,elapsed",
    [
        ("2026-03-29T12:00", "2026-03-28T23:00:00+00:00", 11),
        ("2026-10-25T12:00", "2026-10-24T22:00:00+00:00", 13),
        ("2026-10-30T12:00", "2026-10-29T23:00:00+00:00", 12),
    ],
)
def test_since_local_midnight(run_example, local_timezone, noon, start, elapsed):
    """From midnight to noon it can be 11 or 13 hours, when the clocks change."""
    local_timezone("Europe/Stockholm")
    now = dt.datetime.fromisoformat(noon).astimezone(dt.timezone.utc)
    midnight = dt.datetime.fromisoformat(start)
    event = Event(
        timestamp=midnight - dt.timedelta(hours=1),
        duration=48 * 3600,
        data={"status": "not-afk"},
    )
    output, period = run_example(now, [event])
    assert period == (midnight, now)
    assert output == f"Total time spent on computer today: {elapsed}:00:00"


NOON = dt.datetime(2026, 10, 30, 12, tzinfo=dt.timezone.utc)


def minutes(start, stop, **data):
    timestamp = NOON - dt.timedelta(hours=4) + dt.timedelta(minutes=start)
    return Event(timestamp=timestamp, duration=(stop - start) * 60, data=data)


def tab(start, stop, audible=True):
    url = "https://example.com/"
    return minutes(start, stop, url=url, title="video", audible=audible)


# The keyboard was used for ten minutes, then a video ran in the browser in front.
TYPED_THEN_WATCHED = {
    "afk": [minutes(0, 10, status="not-afk"), minutes(10, 120, status="afk")],
    "window": [
        minutes(0, 10, app="Code", title="main.py"),
        minutes(10, 60, app="Firefox", title="video"),
        minutes(60, 120, app="Zoom", title='the "big" call'),
    ],
}


@pytest.mark.parametrize(
    "browsers,expected",
    [
        ([], "0:10:00"),
        ([("aw-watcher-web-firefox_desk", HOST, [tab(5, 40)])], "0:40:00"),
        ([("aw-watcher-web-firefox_desk", HOST, [tab(10, 40, False)])], "0:10:00"),
        # Sound behind another window is not watched
        ([("aw-watcher-web-firefox_desk", HOST, [tab(60, 100)])], "0:10:00"),
        ([("aw-watcher-web-firefox_other", "other", [tab(10, 40)])], "0:10:00"),
        # The bucket in use counts, not an old one
        (
            [
                ("aw-watcher-web-firefox", HOST, []),
                ("aw-watcher-web-firefox_desk", HOST, [tab(10, 40)]),
            ],
            "0:40:00",
        ),
        # Older browser extensions didn't know the computer's name. They count
        # only if no browser is known to be on this computer.
        ([("aw-watcher-web-firefox", "unknown", [tab(10, 40)])], "0:40:00"),
        (
            [
                ("aw-watcher-web-firefox", "unknown", [tab(10, 50)]),
                ("aw-watcher-web-chrome_desk", HOST, [tab(10, 20, False)]),
            ],
            "0:10:00",
        ),
    ],
)
def test_sound_in_the_browser_in_front_counts(
    run_example, local_timezone, browsers, expected
):
    local_timezone("UTC")
    output, _ = run_example(NOON, **TYPED_THEN_WATCHED, browsers=browsers)
    assert output == f"Total time spent on computer today: {expected}"


@pytest.mark.parametrize(
    "pattern,expected",
    [
        ("", "0:10:00"),
        ("Zoom|Teams", "1:10:00"),  # an app
        ('"big" call', "1:10:00"),  # a title
        ("Zoom|C:\\\\", "1:10:00"),  # ends in a backslash, like the query's \\"
        (2048, "0:10:00"),  # older web UIs stored the text "2048" as a number
    ],
)
def test_always_active_apps_count(run_example, local_timezone, pattern, expected):
    local_timezone("UTC")
    output, _ = run_example(NOON, **TYPED_THEN_WATCHED, always_active=pattern)
    assert output == f"Total time spent on computer today: {expected}"


def test_a_quote_in_the_name_of_the_computer(run_example, local_timezone, monkeypatch):
    local_timezone("UTC")
    host = 'desk"work'
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    for name, prefix in [("WINDOW", "window"), ("AFK", "afk")]:
        monkeypatch.setitem(globals(), name, f"aw-watcher-{prefix}_{host}")
    monkeypatch.setitem(globals(), "HOST", host)
    browsers = [(f"aw-watcher-web-firefox_{host}", host, [tab(10, 40)])]
    output, _ = run_example(NOON, **TYPED_THEN_WATCHED, browsers=browsers)
    assert output == "Total time spent on computer today: 0:40:00"


def test_says_which_data_is_missing(run_example, local_timezone):
    local_timezone("UTC")
    with pytest.raises(SystemExit, match="No data from aw-watcher-afk on a"):
        run_example(NOON, **{**TYPED_THEN_WATCHED, "afk": None})


def test_works_without_the_window_watcher(run_example, local_timezone):
    local_timezone("UTC")
    browsers = [("aw-watcher-web-firefox_desk", HOST, [tab(10, 40)])]
    output, _ = run_example(
        NOON,
        **{**TYPED_THEN_WATCHED, "window": None},
        browsers=browsers,
        always_active="Zoom",
    )
    assert output == "Total time spent on computer today: 0:10:00"
