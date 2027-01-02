"""The example that sends hours to Beeminder, against a real query engine and a fake Beeminder."""

import importlib.util
import hashlib
import json
import sys
import time as clock
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages import MemoryStorage
from aw_query import query as run_query

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "send_to_beeminder.py"
spec = importlib.util.spec_from_file_location("send_to_beeminder", EXAMPLE)
assert spec and spec.loader
example = importlib.util.module_from_spec(spec)
spec.loader.exec_module(example)

CLASSES = [
    {"name": ["Work"], "rule": {"type": "regex", "regex": "mail"}},
    {"name": ["Work", "Programming"], "rule": {"type": "regex", "regex": "vim"}},
    {"name": ["Workout"], "rule": {"type": "regex", "regex": "yoga"}},
]


def at(day, hour, minute=0):
    return datetime(2026, 1, day, hour, minute).astimezone()


def to_json(value):
    if isinstance(value, timedelta):
        return value.total_seconds()
    return value.isoformat()


@pytest.fixture
def run(monkeypatch, capsys):
    """Runs the example at noon on 8 January and returns (sent, output)."""
    datastore = Datastore(MemoryStorage, testing=True)
    # Another computer, older than this one, whose bucket IDs contain those of this one
    for bucket, kind in (("window", "currentwindow"), ("afk", "afkstatus")):
        datastore.create_bucket(f"aw-watcher-{bucket}_desk2", kind, "test", "desk2")
    for bucket, kind in (
        ("aw-watcher-window_desk", "currentwindow"),
        ("aw-watcher-afk_desk", "afkstatus"),
        ("aw-watcher-web-firefox_desk", "web.tab.current"),
    ):
        datastore.create_bucket(bucket, kind, "test", "desk")

    def insert(bucket, start, minutes, **data):
        datastore[bucket].insert(
            Event(timestamp=start, duration=timedelta(minutes=minutes), data=data)
        )

    def record(start, minutes, title, app="Editor", url=None, status="not-afk"):
        insert("aw-watcher-afk_desk", start, minutes, status=status)
        insert("aw-watcher-window_desk", start, minutes, app=app, title=title)
        if url:
            tab = {"url": url, "title": title, "audible": False}
            insert("aw-watcher-web-firefox_desk", start, minutes, **tab)

    record(at(1, 10), 60, "vim, more than seven days ago")
    record(at(5, 10), 60, "vim")
    record(at(5, 11), 30, "mail")
    record(at(5, 12), 30, "yoga")
    record(at(6, 2), 15, "vim, still the day before")
    record(at(6, 10), 30, "a", app="Firefox", url="https://www.example.org/a")
    record(at(6, 11), 30, "b", app="Firefox", url="https://sub.example.org/b")
    record(at(6, 12), 30, "c", app="Firefox", url="https://notexample.org/c")
    record(at(7, 10), 60, "vim, but nobody there", status="afk")
    insert(
        "aw-watcher-window_desk", at(4, 10), 60, app="Editor", title="no afk watcher"
    )

    settings: dict = {"classes": CLASSES}

    class Client:
        def __init__(self, name):
            pass

        def get_buckets(self):
            return datastore.buckets()

        def get_setting(self, key):
            return settings.get(key)

        def get_events(self, bucket, limit, start, end):
            return datastore[bucket].get(limit, start, end)

        def query(self, query, periods):
            results = [run_query("t", query, a, b, datastore) for a, b in periods]
            return json.loads(json.dumps(results, default=to_json))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 8, 12)

    monkeypatch.setattr(example, "ActivityWatchClient", Client)
    monkeypatch.setattr(example, "datetime", Clock)
    monkeypatch.setenv("BEEMINDER_USERNAME", "me")
    monkeypatch.setenv("BEEMINDER_TOKEN", "secret")

    def run(*args, since="2026-01-01", status=200, text="", **changed_settings):
        settings.update(changed_settings)
        sent = []

        def post(url, data, timeout):
            sent.append((url, data))
            return SimpleNamespace(ok=status < 400, status_code=status, text=text)

        monkeypatch.setattr(example.requests, "post", post)
        argv = ["x", "goal", "--hostname", "desk", "--since", since, *args]
        monkeypatch.setattr(sys, "argv", argv)
        example.main()
        out = capsys.readouterr().out
        assert "secret" not in out
        return sent, out

    run.datastore = datastore  # type: ignore[attr-defined]
    run.insert = insert  # type: ignore[attr-defined]
    return run


def values(sent):
    return {data["daystamp"]: data["value"] for _, data in sent}


def test_category_includes_those_below_it_and_night_belongs_to_the_day_before(run):
    sent, out = run("--category", "Work")
    # 1 January is too long ago, on 2 to 4 and on 8 January nothing was recorded
    assert values(sent) == {"20260105": 1.75, "20260106": 0, "20260107": 0}
    assert "2026-01-04  left out" in out


def test_one_subcategory(run):
    assert values(run("--category", "Work > Programming")[0])["20260105"] == 1.25


def test_start_of_day_from_the_settings(run):
    sent, _ = run("--category", "Work", startOfDay="00:00")
    assert values(sent) == {"20260105": 1.5, "20260106": 0.25, "20260107": 0}


@pytest.mark.parametrize(
    "site",
    [
        "example.org",
        "https://www.Example.org/a",
        "https://example.org?ref=x",
        "example.org#top",
        "example.org:443/?next=https://other.org",
    ],
)
def test_site_includes_subdomains(run, site):
    assert values(run("--site", site)[0])["20260106"] == 1


def test_an_older_bucket_fills_in_for_another_browser(run):
    run.datastore.delete_bucket("aw-watcher-window_desk2")
    chrome = "aw-watcher-web-chrome"
    run.datastore.create_bucket(chrome, "web.tab.current", "test", "unknown")
    tab = {"url": "https://example.org/", "title": "d", "audible": False}
    for bucket, data in (
        ("aw-watcher-afk_desk", {"status": "not-afk"}),
        ("aw-watcher-window_desk", {"app": "Google Chrome", "title": "d"}),
        (chrome, tab),
    ):
        run.insert(bucket, at(6, 14), 30, **data)
    assert values(run("--site", "example.org")[0])["20260106"] == 1.5


def test_a_later_run_replaces_the_numbers_of_the_first(run):
    saved = {}
    for classes in (CLASSES, CLASSES[:1]):
        for _, data in run("--category", "Work", classes=classes)[0]:
            saved[data["requestid"]] = (data["daystamp"], data["value"])
    # Without the category for vim, only the half hour of mail is left
    assert sorted(saved.values()) == [
        ("20260105", 0.5),
        ("20260106", 0),
        ("20260107", 0),
    ]


def test_site_without_any_time_is_mentioned(run):
    sent, out = run("--site", "exmaple.org")
    assert set(values(sent).values()) == {0}
    assert "spelled right" in out


def test_always_active_apps_count(run):
    sent, _ = run("--category", "Work", always_active_pattern="nobody there")
    assert values(sent)["20260107"] == 1


def test_days_before_the_goal_are_not_sent(run):
    sent, _ = run("--category", "Work", since="2026-01-06")
    assert values(sent) == {"20260106": 0, "20260107": 0}


def test_what_beeminder_gets(run):
    url, data = run("--category", "Work")[0][0]
    assert url == "https://www.beeminder.com/api/v1/users/me/goals/goal/datapoints.json"
    computer = hashlib.sha256(b"secret:desk").hexdigest()[:8]
    assert data == {
        "auth_token": "secret",
        "value": 1.75,
        "daystamp": "20260105",
        "comment": "ActivityWatch",
        "requestid": f"activitywatch-{computer}-2026-01-05",
    }
    # Beeminder replaces a number by its requestid: one per day, whatever the number
    ids = [data["requestid"] for _, data in run("--category", "Work")[0]]
    assert len(set(ids)) == 3
    assert ids == [d["requestid"] for _, d in run("--category", "Workout")[0]]


def test_dry_run_sends_nothing_and_needs_no_token(run, monkeypatch):
    monkeypatch.delenv("BEEMINDER_TOKEN")
    sent, out = run("--category", "Work", "--dry-run")
    assert not sent
    assert "2026-01-05  1.75 hours (not sent)" in out


def test_unchanged_number_is_not_an_error(run):
    answer = {"status": 422, "text": "Duplicate datapoint"}
    assert len(run("--category", "Work", **answer)[0]) == 3


@pytest.mark.parametrize(
    "args, status, message",
    [
        (["--category", "Work"], 401, "BEEMINDER_TOKEN"),
        (["--category", "Work"], 404, "name of the goal"),
        (["--category", "Work"], 500, "500"),
        (["--category", "Work"], 422, "422"),
        (["--category", "Wrok"], 200, "Workout"),
        (["--category", "Work > Nope"], 200, "Workout"),
        (["--category", "Work", "--hostname", "nobody"], 200, "desk"),
        (["--category", "Work", "--since", "2026-01-09"], 200, "still to come"),
    ],
)
def test_says_what_is_wrong(run, args, status, message):
    with pytest.raises(SystemExit, match=message):
        run(*args, status=status)


def test_categories_that_were_never_saved(run):
    # The web UI shows its own defaults then, and the script can't know them
    with pytest.raises(SystemExit, match="Restore defaults"):
        run("--category", "Work", classes=None)


@pytest.mark.parametrize("args", [("--site", ""), ("--category", " ")])
def test_empty_name(run, args):
    with pytest.raises(SystemExit):
        run(*args)


def test_days_around_a_clock_change(monkeypatch):
    tzset = getattr(clock, "tzset", None)
    if tzset is None:
        pytest.skip("needs tzset")
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Europe/Stockholm")
            tzset()
            now = datetime(2026, 3, 30, 12).astimezone()
            periods = example.day_periods(now, now.date() - timedelta(days=2), time(0))
            hours = [
                (end - start).total_seconds() / 3600 for start, end in periods.values()
            ]
    finally:
        tzset()  # after the context has put TZ back
    assert hours == [24, 23, 24]


def test_days_follow_the_local_clock():
    now = datetime(2026, 1, 8, 3, 59).astimezone()
    periods = example.day_periods(now, now.date() - timedelta(days=3), time(4))
    assert [day.day for day in periods] == [5, 6, 7]
    ends = [end for _, end in periods.values()]
    assert ends[:-1] == [start for start, _ in periods.values()][1:]
    assert ends[-1] > now
