"""What counts as activity without the keyboard, in the commands that print totals."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages import MemoryStorage
from aw_query import query as run_query
from click.testing import CliRunner

from aw_client import cli

START = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def _to_json(value):
    if isinstance(value, timedelta):
        return value.total_seconds()
    return value.isoformat()


def run(monkeypatch, command, browsers, computers=("desk",), pattern=None):
    datastore = Datastore(MemoryStorage, testing=True)

    def insert(bucket_id, bucket_type, hostname, *events):
        bucket = datastore.create_bucket(bucket_id, bucket_type, "test", hostname)
        for start, stop, data in events:
            bucket.insert(
                Event(
                    timestamp=START + timedelta(minutes=start),
                    duration=timedelta(minutes=stop - start),
                    data=data,
                )
            )

    # An hour of video; the keyboard was used for the first ten minutes. Both
    # browsers are in the window bucket, so a wrongly chosen one would count.
    # Any bucket shows that there is another computer, not only a window bucket.
    for other in computers[1:]:
        insert(f"aw-watcher-afk_{other}", "afkstatus", other)
    insert(
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        (0, 30, {"app": "Google Chrome", "title": "video 2048"}),
        (30, 60, {"app": "Firefox", "title": "video"}),
    )
    insert(
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        (0, 10, {"status": "not-afk"}),
        (10, 60, {"status": "afk"}),
    )
    for bucket_id, (hostname, minutes) in browsers.items():
        tab = {"url": "https://example.com/", "title": "video", "audible": True}
        insert(bucket_id, "web.tab.current", hostname, (0, minutes, tab))

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def get_buckets(self):
            return datastore.buckets()

        def get_setting(self, key):
            assert key == "always_active_pattern"
            if isinstance(pattern, Exception):
                raise pattern
            return pattern

        def query(self, query, periods, **kwargs):
            results = [
                run_query("test", query, start, stop, datastore)
                for start, stop in periods
            ]
            return json.loads(json.dumps(results, default=_to_json))

    monkeypatch.setattr(cli.aw_client, "ActivityWatchClient", Client)
    monkeypatch.setattr(cli, "get_classes", lambda *_: [])

    result = CliRunner().invoke(
        cli.main, [command, "desk", "--start", "2026-01-01", "--stop", "2026-01-03"]
    )
    assert result.exit_code == 0, (result.output, result.exception)
    label = "Active time:" if command == "summary" else "Total duration:"
    return result.output.split(label)[1].split()[0]


@pytest.mark.parametrize("command", ["report", "canonical"])
@pytest.mark.parametrize(
    "browsers, total, computers",
    [
        # bucket ID -> (hostname, minutes with sound)
        ({}, "0:10:00", ["desk"]),
        ({"aw-watcher-web-chrome_desk": ("desk", 30)}, "0:30:00", ["desk"]),
        # Old extensions don't know the computer's name.
        ({"aw-watcher-web-chrome": ("unknown", 30)}, "0:30:00", ["desk"]),
        # ... so with a second computer, the sound could be from there.
        ({"aw-watcher-web-chrome": ("unknown", 30)}, "0:10:00", ["desk", "other"]),
        # ... but are ignored when this computer has a browser bucket.
        (
            {
                "aw-watcher-web-chrome_desk": ("desk", 20),
                "aw-watcher-web-firefox": ("unknown", 40),
            },
            "0:20:00",
            ["desk"],
        ),
        ({"aw-watcher-web-chrome_other": ("other", 30)}, "0:10:00", ["desk"]),
    ],
)
def test_sound_in_a_tab_counts_as_active(
    monkeypatch, command, browsers, total, computers
):
    assert run(monkeypatch, command, browsers, computers) == total


@pytest.mark.parametrize("command", ["report", "canonical", "summary"])
@pytest.mark.parametrize(
    "pattern, total",
    [
        (None, "0:10:00"),
        ("", "0:10:00"),
        ("Firefox|Zoom", "0:40:00"),  # an app
        ("vid.o", "1:00:00"),  # a title
        (2048, "0:30:00"),  # a title; how older web UIs stored the text "2048"
        (RuntimeError("no settings"), "0:10:00"),
    ],
)
def test_always_active_pattern_from_the_settings(monkeypatch, command, pattern, total):
    assert run(monkeypatch, command, {}, pattern=pattern) == total
