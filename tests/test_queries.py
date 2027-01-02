"""Tests for the multidevice query helpers in aw_client.queries.

The generated queries are executed with aw-core's query2 engine against an
in-memory datastore, so they are checked end to end without a running server.
"""

import re
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages import MemoryStorage
from aw_query import query2

from aw_client.queries import (
    AndroidQueryParams,
    DesktopQueryParams,
    browserEvents,
    browsersWithAllBuckets,
    browsersWithBuckets,
    canonicalEvents,
    canonicalMultideviceEvents,
    customBrowsersWithBuckets,
    fullDesktopQuery,
    isAndroidParams,
    isDesktopParams,
    multideviceHostParams,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
CLASSES = [(["Work"], {"type": "regex", "regex": "code"})]


def _t(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


Span = Tuple[float, float, Dict[str, Any]]


def _insert(ds: Datastore, bid: str, btype: str, host: str, spans: List[Span]):
    bucket = ds.create_bucket(bid, btype, "test-client", host)
    for start, end, data in spans:
        bucket.insert(
            Event(
                timestamp=_t(start), duration=timedelta(minutes=end - start), data=data
            )
        )


def _run(ds: Datastore, query: str) -> List[dict]:
    return query2.query("test", query, _t(-60), _t(24 * 60), ds)


def _minutes(events: List[dict]) -> float:
    return sum(e["duration"].total_seconds() for e in events) / 60


def _assert_no_overlap(events: List[dict]):
    events = sorted(events, key=lambda e: e["timestamp"])
    for a, b in zip(events, events[1:]):
        assert a["timestamp"] + a["duration"] <= b["timestamp"]


@pytest.fixture
def datastore():
    return Datastore(MemoryStorage, testing=True)


def _buckets(ds: Datastore) -> Dict[str, Dict[str, Any]]:
    """Bucket metadata in the shape returned by ActivityWatchClient.get_buckets()."""
    buckets = ds.buckets()
    for bid, bucket in buckets.items():
        bucket.setdefault("last_updated", None)
        last = ds[bid].get(limit=1)
        if last:
            bucket["last_updated"] = (last[0].timestamp + last[0].duration).isoformat()
    return buckets


@pytest.mark.parametrize("builder", ["desktop", "android", "multidevice"])
@pytest.mark.parametrize(
    "category,pattern,title",
    [
        ("Work", "Editor", "Editor"),
        ("Arbete ä", "Editor", "Editor"),
        ("Focus 😀", "Editor", "Editor"),
        ("Focus", "ä", "ä"),
        ("Focus", "😀", "😀"),
        ('Quoted "work"', r'Editor\s+"file"', 'Editor "file"'),
        # A rule ending in a backslash used to escape the closing quote, so the
        # whole generated query failed to parse (ActivityWatch/aw-client#190).
        ("Drive C", r"C:\\", "C:\\"),
    ],
)
def test_canonical_category_roundtrip(datastore, builder, category, pattern, title):
    classes = [([category], {"type": "regex", "regex": pattern})]
    desktop = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        classes=classes,
    )
    android = AndroidQueryParams(
        bid_android="aw-watcher-android_phone", classes=classes
    )
    for bid, host, start in [
        (desktop.bid_window, "desk", 0),
        (android.bid_android, "phone", 10),
    ]:
        _insert(
            datastore,
            bid,
            "currentwindow",
            host,
            [(start, start + 10, {"app": title, "title": title})],
        )
    _insert(
        datastore,
        desktop.bid_afk,
        "afkstatus",
        "desk",
        [(0, 10, {"status": "not-afk"})],
    )

    def run():
        fragment = (
            canonicalMultideviceEvents([desktop, android])
            if builder == "multidevice"
            else canonicalEvents(desktop if builder == "desktop" else android)
        )
        return _run(datastore, fragment + "\nRETURN = events;")

    events = run()
    assert _minutes(events) == pytest.approx(20 if builder == "multidevice" else 10)
    assert all(e["data"]["$category"] == [category] for e in events)
    for params in (desktop, android):
        params.filter_classes = [[category]]
    assert _minutes(run()) == pytest.approx(_minutes(events))
    for params in (desktop, android):
        params.filter_classes = [["Nonmatching category"]]
    assert run() == []


def test_desktop_and_android_union(datastore):
    ds = datastore
    # Desktop: 60 min of window events, but only the first 40 min are not-afk.
    _insert(
        ds,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(0, 60, {"app": "code", "title": "x"})],
    )
    _insert(
        ds,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 40, {"status": "not-afk"}), (40, 60, {"status": "afk"})],
    )
    # Phone (synced, no afk bucket): 30-50 overlaps desktop's active time for
    # 10 min, then fills 10 min of the desktop's afk time. 100-110 is disjoint.
    _insert(
        ds,
        "aw-watcher-android-synced-from-phone",
        "currentwindow",
        "phone",
        [(30, 50, {"app": "Chat"}), (100, 110, {"app": "Chat"})],
    )

    host_params = multideviceHostParams(_buckets(ds), classes=CLASSES)
    assert [type(p) for p in host_params] == [DesktopQueryParams, AndroidQueryParams]

    query = canonicalMultideviceEvents(host_params) + "\nRETURN = events;"
    events = _run(ds, query)

    _assert_no_overlap(events)
    # desk 0-40 (40) + phone 40-50 (10) + phone 100-110 (10)
    assert _minutes(events) == pytest.approx(60)
    assert _minutes([e for e in events if e["data"]["app"] == "code"]) == pytest.approx(
        40
    )
    assert all("$category" in e["data"] for e in events)


def test_android_events_not_merged_before_union(datastore):
    """Merged Android events would keep only their first timestamp and claim
    time the phone was not in use (here: the desktop's active time)."""
    ds = datastore
    _insert(
        ds,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(10, 100, {"app": "code", "title": "x"})],
    )
    _insert(
        ds,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(10, 100, {"status": "not-afk"})],
    )
    # Same app used twice on the phone, before and after the desktop session.
    _insert(
        ds,
        "aw-watcher-android-synced-from-phone",
        "currentwindow",
        "phone",
        [(0, 10, {"app": "Chat"}), (100, 110, {"app": "Chat"})],
    )

    host_params = multideviceHostParams(_buckets(ds), classes=CLASSES)
    events = _run(ds, canonicalMultideviceEvents(host_params) + "\nRETURN = events;")
    assert _minutes(events) == pytest.approx(110)
    assert _minutes([e for e in events if e["data"]["app"] == "Chat"]) == pytest.approx(
        20
    )


def test_host_priority_order(datastore):
    ds = datastore
    for host in ["a", "b"]:
        _insert(
            ds,
            f"aw-watcher-window_{host}",
            "currentwindow",
            host,
            [(0, 30, {"app": f"app-{host}", "title": ""})],
        )
        _insert(
            ds,
            f"aw-watcher-afk_{host}",
            "afkstatus",
            host,
            [(0, 30, {"status": "not-afk"})],
        )
    buckets = _buckets(ds)

    for order in (["a", "b"], ["b", "a"]):
        host_params = multideviceHostParams(buckets, hosts=order, classes=CLASSES)
        events = _run(
            ds, canonicalMultideviceEvents(host_params) + "\nRETURN = events;"
        )
        assert {e["data"]["app"] for e in events} == {f"app-{order[0]}"}
        assert _minutes(events) == pytest.approx(30)


def test_not_afk_is_combined(datastore):
    ds = datastore
    _insert(
        ds,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(0, 60, {"app": "code", "title": "x"})],
    )
    _insert(
        ds,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 20, {"status": "not-afk"}), (20, 60, {"status": "afk"})],
    )
    _insert(
        ds,
        "aw-watcher-android_phone",
        "currentwindow",
        "phone",
        [(30, 40, {"app": "Chat"})],
    )
    host_params = multideviceHostParams(_buckets(ds), classes=CLASSES)
    not_afk = _run(ds, canonicalMultideviceEvents(host_params) + "\nRETURN = not_afk;")
    assert _minutes(not_afk) == pytest.approx(30)


def test_empty_host_list():
    assert "events = [];" in canonicalMultideviceEvents([])


def _meta(
    btype: str, hostname: Optional[str], last_updated: str = "2026-01-01"
) -> dict:
    return {"type": btype, "hostname": hostname, "last_updated": last_updated}


def test_discovery_from_bucket_metadata():
    buckets = {
        # Local desktop host
        "aw-watcher-window_laptop.localdomain": _meta(
            "currentwindow", "laptop.localdomain", "2026-09-01"
        ),
        "aw-watcher-afk_laptop.localdomain": _meta(
            "afkstatus", "laptop.localdomain", "2026-09-01"
        ),
        # Similar-named older host (must not be confused with the one above)
        "aw-watcher-window_laptop.local": _meta(
            "currentwindow", "laptop.local", "2023-01-01"
        ),
        "aw-watcher-afk_laptop.local": _meta("afkstatus", "laptop.local", "2023-01-01"),
        # Desktop host synced via aw-sync
        "aw-watcher-window_desktop-synced-from-desktop": _meta(
            "currentwindow", "desktop", "2025-01-01"
        ),
        "aw-watcher-afk_desktop-synced-from-desktop": _meta(
            "afkstatus", "desktop", "2025-01-01"
        ),
        # Synced phone with a stray test bucket that must not be picked
        "aw-watcher-android-test-synced-from-phone": _meta(
            "currentwindow", "phone", "2026-09-20"
        ),
        "aw-watcher-android-synced-from-phone": _meta(
            "currentwindow", "phone", "2026-09-10"
        ),
        "aw-watcher-android-unlock-synced-from-phone": _meta(
            "os.lockscreen.unlocks", "phone"
        ),
        # Hosts that cannot be queried
        "aw-watcher-window_windowonly": _meta("currentwindow", "windowonly"),
        "aw-watcher-web-firefox": _meta("web.tab.current", "unknown"),
        "aw-stopwatch": _meta("general.stopwatch", "unknown"),
    }
    params = multideviceHostParams(
        buckets, filter_afk=False, always_active_pattern="zoom"
    )

    desktop = [p for p in params if isDesktopParams(p)]
    android = [p for p in params if isAndroidParams(p)]
    assert [p.bid_window for p in desktop] == [
        "aw-watcher-window_laptop.localdomain",
        "aw-watcher-window_desktop-synced-from-desktop",
        "aw-watcher-window_laptop.local",
    ]
    assert [p.bid_afk for p in desktop][
        1
    ] == "aw-watcher-afk_desktop-synced-from-desktop"
    assert [p.bid_android for p in android] == ["aw-watcher-android-synced-from-phone"]
    # Desktop hosts come first by default
    assert params[: len(desktop)] == desktop
    assert all(not p.filter_afk for p in params)
    assert all(p.always_active_pattern == "zoom" for p in desktop)

    # Explicit host list selects and orders, skipping hosts without buckets
    params = multideviceHostParams(buckets, hosts=["phone", "missing", "desktop"])
    assert [type(p) for p in params] == [AndroidQueryParams, DesktopQueryParams]


def test_discovery_prefers_local_over_synced_copy():
    buckets = {
        "aw-watcher-window_desk": _meta("currentwindow", "desk", "2026-01-01"),
        "aw-watcher-afk_desk": _meta("afkstatus", "desk", "2026-01-01"),
        "aw-watcher-window_desk-synced-from-desk": _meta(
            "currentwindow", "desk", "2026-01-02"
        ),
        "aw-watcher-afk_desk-synced-from-desk": _meta(
            "afkstatus", "desk", "2026-01-02"
        ),
    }
    (params,) = multideviceHostParams(buckets)
    assert isDesktopParams(params)
    assert params.bid_window == "aw-watcher-window_desk"
    assert params.bid_afk == "aw-watcher-afk_desk"


def test_discovery_falls_back_to_synced_from_suffix():
    buckets = {
        "aw-watcher-window_desk-synced-from-desk": {"type": "currentwindow"},
        "aw-watcher-afk_desk-synced-from-desk": {"type": "afkstatus"},
    }
    (params,) = multideviceHostParams(buckets)
    assert isDesktopParams(params)
    assert params.bid_window == "aw-watcher-window_desk-synced-from-desk"


def test_discovery_browser_buckets_desktop_only():
    buckets = {
        "aw-watcher-window_desk": _meta("currentwindow", "desk"),
        "aw-watcher-afk_desk": _meta("afkstatus", "desk"),
        "aw-watcher-web-firefox_desk": _meta("web.tab.current", "desk"),
        # Browser bucket without a host cannot be attributed
        "aw-watcher-web-chrome": _meta("web.tab.current", "unknown"),
        "aw-watcher-android-synced-from-phone": _meta("currentwindow", "phone"),
        "aw-watcher-android-web-synced-from-phone": _meta("web.tab.current", "phone"),
    }
    desk, phone = multideviceHostParams(buckets)
    assert isDesktopParams(desk)
    assert desk.bid_browsers == ["aw-watcher-web-firefox_desk"]
    assert isAndroidParams(phone)
    assert phone.bid_browsers == []

    # Explicit bid_browsers is passed to desktop hosts only
    desk, phone = multideviceHostParams(buckets, bid_browsers=["x"])
    assert desk.bid_browsers == ["x"]
    assert phone.bid_browsers == []


def test_discovery_priority_uses_selected_buckets():
    buckets = {
        # phone1's newest bucket is a test bucket that is not selected
        "aw-watcher-android-synced-from-phone1": _meta(
            "currentwindow", "phone1", "2026-01-01"
        ),
        "aw-watcher-android-test-synced-from-phone1": _meta(
            "currentwindow", "phone1", "2026-09-01"
        ),
        "aw-watcher-android-synced-from-phone2": _meta(
            "currentwindow", "phone2", "2026-06-01"
        ),
    }
    params = multideviceHostParams(buckets)
    assert [p.bid_android for p in params if isAndroidParams(p)] == [
        "aw-watcher-android-synced-from-phone2",
        "aw-watcher-android-synced-from-phone1",
    ]


def test_discovery_order_on_aw_server_rust():
    """aw-server-rust leaves last_updated empty and has the time in metadata.end."""

    def meta(btype: str, hostname: str, end: Optional[str]) -> dict:
        return {
            "type": btype,
            "hostname": hostname,
            "last_updated": None,
            "metadata": {"start": None, "end": end},
        }

    buckets = {
        "aw-watcher-window_a-new": meta("currentwindow", "a-new", "2026-09-01"),
        "aw-watcher-afk_a-new": meta("afkstatus", "a-new", "2026-09-01"),
        # The same computer's window bucket from before it was renamed, and an empty one
        "aw-watcher-window_a-older-name": meta("currentwindow", "a-new", "2022-01-01"),
        "aw-watcher-window_a-unused": meta("currentwindow", "a-new", None),
        "aw-watcher-window_b-old": meta("currentwindow", "b-old", "2023-01-01"),
        "aw-watcher-afk_b-old": meta("afkstatus", "b-old", "2023-01-01"),
    }
    for order in (list(buckets), list(reversed(buckets))):
        params = multideviceHostParams({bid: buckets[bid] for bid in order})
        assert [p.bid_window for p in params if isDesktopParams(p)] == [
            "aw-watcher-window_a-new",
            "aw-watcher-window_b-old",
        ]


def test_discovery_unknown_hostname_falls_back_to_data():
    buckets = {
        "aw-import-screentime_ipad": {
            "type": "app",
            "hostname": "unknown",
            "data": {"hostname": "ipad"},
        },
    }
    (params,) = multideviceHostParams(buckets)
    assert isAndroidParams(params)
    assert params.bid_android == "aw-import-screentime_ipad"


def test_audible_browser_counts_as_active(datastore):
    ds = datastore
    _insert(
        ds,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(0, 60, {"app": "Firefox", "title": "video"})],
    )
    _insert(
        ds,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 20, {"status": "not-afk"}), (20, 60, {"status": "afk"})],
    )
    _insert(
        ds,
        "aw-watcher-web-firefox_desk",
        "web.tab.current",
        "desk",
        [(0, 60, {"url": "https://example.com", "title": "video", "audible": True})],
    )
    host_params = multideviceHostParams(_buckets(ds), classes=CLASSES)
    events = _run(ds, canonicalMultideviceEvents(host_params) + "\nRETURN = events;")
    assert _minutes(events) == pytest.approx(60)


def test_browser_bucket_not_matched_by_hostname():
    buckets = [
        "aw-watcher-web-firefox_chrome-box",
        "aw-watcher-web-chrome_chrome-box",
        "aw-watcher-web-firefox-synced-from-chrome-box",
    ]
    assert dict(browsersWithBuckets(buckets)) == {
        "firefox": "aw-watcher-web-firefox_chrome-box",
        "chrome": "aw-watcher-web-chrome_chrome-box",
    }
    assert dict(browsersWithBuckets(buckets[2:])) == {
        "firefox": "aw-watcher-web-firefox-synced-from-chrome-box"
    }


from aw_client.queries import escape_doublequote


def test_escape_doublequote():
    # Regression: this once used a JS-style regex ('/"/g') and never matched.
    assert (
        escape_doublequote('aw-watcher-window_"host"') == 'aw-watcher-window_\\"host\\"'
    )
    assert escape_doublequote("no quotes") == "no quotes"
    assert escape_doublequote("") == ""


@pytest.mark.parametrize("with_browser", [True, False])
@pytest.mark.parametrize("explicit_classes", [True, False])
def test_full_desktop_params_unchanged(monkeypatch, explicit_classes, with_browser):
    classes = deepcopy(CLASSES)
    monkeypatch.setattr("aw_client.queries.get_classes", lambda: classes)
    params = DesktopQueryParams(
        bid_window='aw-watcher-window_"desk"',
        bid_afk='aw-watcher-afk_"desk"',
        bid_browsers=['aw-watcher-web-chrome_"desk"'] if with_browser else [],
        classes=deepcopy(CLASSES) if explicit_classes else None,
        filter_classes=[["Work"]],
    )
    before = asdict(params)
    fresh = deepcopy(params)
    browsers = params.bid_browsers
    caller_classes = params.classes
    filters = params.filter_classes
    first = fullDesktopQuery(params)
    second = fullDesktopQuery(params)

    assert asdict(params) == before
    assert params.bid_browsers is browsers
    assert params.classes is caller_classes
    assert params.filter_classes is filters
    assert classes == CLASSES
    assert first == second == fullDesktopQuery(fresh)


@pytest.mark.parametrize("with_browser", [True, False])
@pytest.mark.parametrize("explicit_classes", [True, False])
@pytest.mark.parametrize("quoted", [False, True])
def test_full_desktop_repeated_query_execution(
    datastore, monkeypatch, quoted, explicit_classes, with_browser
):
    monkeypatch.setattr("aw_client.queries.get_classes", lambda: deepcopy(CLASSES))
    host = '"desk"' if quoted else "desk"
    window = "aw-watcher-window_" + host
    afk = "aw-watcher-afk_" + host
    browser = "aw-watcher-web-chrome_" + host
    _insert(
        datastore,
        window,
        "currentwindow",
        host,
        [(0, 5, {"app": "Google Chrome", "title": "code"})],
    )
    _insert(
        datastore,
        afk,
        "afkstatus",
        host,
        [(0, 5, {"status": "not-afk"})],
    )
    _insert(
        datastore,
        browser,
        "web.tab.current",
        host,
        [
            (
                0,
                5,
                {"url": "https://example.com/code", "title": "code", "audible": False},
            )
        ],
    )
    params = DesktopQueryParams(
        bid_window=window,
        bid_afk=afk,
        bid_browsers=[browser] if with_browser else [],
        classes=deepcopy(CLASSES) if explicit_classes else None,
        filter_classes=[["Work"]],
    )
    before = asdict(params)
    for _ in range(2):
        result = query2.query("test", fullDesktopQuery(params), _t(0), _t(5), datastore)
        assert result["window"]["duration"] == timedelta(minutes=5)
        assert result["browser"]["duration"] == (
            timedelta(minutes=5) if with_browser else 0
        )
        if with_browser:
            assert (
                result["browser"]["urls"][0]["data"]["url"]
                == "https://example.com/code"
            )
        else:
            assert result["browser"]["urls"] == []
        assert result["events"][0]["data"]["$category"] == ["Work"]
        assert asdict(params) == before


# pytest-flask is installed in the release build's shared environment and reserves
# the fixture name "app" for a Flask application, including parametrized values.
@pytest.mark.parametrize(
    "browser,app_name",
    [
        ("chromium", "Chromium"),
        ("chromium", "chromium.exe"),
        ("arc", "Arc"),
        ("arc", "Arc.exe"),
        ("arc", "arc"),
        ("arc", "arc.exe"),
        ("dia", "Dia"),
        ("dia", "Dia.exe"),
        ("dia", "dia"),
        ("dia", "dia.exe"),
        ("helium", "Helium"),
        ("helium", "helium"),
        ("helium", "helium.exe"),
        ("helium", "net.imput.helium"),
        ("chrome", "Google Chrome"),
        ("firefox", "Firefox"),
        # Names that only a pattern covers, or that are not the browser's own
        ("chrome", "google-chrome"),
        ("chrome", "com.google.Chrome"),
        ("chrome", "ungoogled-chromium"),
        ("chrome", "Thorium-browser"),
        ("firefox", "firefox-esr"),
        ("firefox", "firefox_firefox"),
        ("firefox", "LibreWolf"),
        ("firefox", "zen-beta"),
        ("zen", "zen"),
        ("floorp", "Floorp"),
        ("brave", "Brave Browser"),
        ("edge", "Microsoft-edge"),
        ("edge", "microsoft-edge-dev"),
        ("vivaldi", "Vivaldi"),
        ("opera", "opera"),
        ("orion", "Orion"),
        ("yandex", "yandex_browser"),
        ("safari", "Safari"),
    ],
)
@pytest.mark.parametrize("synced", [False, True])
def test_browser_bucket_alias_duration(datastore, browser, app_name, synced):
    suffix = "-synced-from-desk" if synced else "_desk"
    bid = f"aw-watcher-web-{browser}{suffix}"
    _insert(
        datastore,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(0, 5, {"app": app_name, "title": "page"})],
    )
    _insert(
        datastore,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 5, {"status": "not-afk"})],
    )
    _insert(
        datastore,
        bid,
        "web.tab.current",
        "desk",
        [(0, 5, {"url": "https://example.test/page", "title": "page"})],
    )
    params = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        bid_browsers=[bid],
        classes=CLASSES,
    )
    result = query2.query(
        "test", fullDesktopQuery(params), _t(-60), _t(24 * 60), datastore
    )
    assert result["window"]["duration"] == timedelta(seconds=300)
    assert result["browser"]["duration"] == timedelta(seconds=300)
    assert [event["data"]["url"] for event in result["browser"]["urls"]] == [
        "https://example.test/page"
    ]


@pytest.mark.parametrize(
    "browser,app_name",
    [
        ("chromium", "Chromium"),
        ("arc", "Arc"),
        ("dia", "Dia"),
        ("helium", "Helium"),
        ("brave", "Brave-browser"),
        ("brave", "Brave Browser"),
        ("brave", "brave.exe"),
        ("brave", "brave"),
    ],
)
@pytest.mark.parametrize("dedicated", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_browser_bucket_alias_chrome_fallback_and_precedence(
    datastore, browser, app_name, dedicated, reverse
):
    _insert(
        datastore,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [
            (0, 5, {"app": app_name, "title": "fork"}),
            (5, 10, {"app": "Google Chrome", "title": "chrome"}),
        ],
    )
    _insert(
        datastore,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 10, {"status": "not-afk"})],
    )
    chrome_bid = "aw-watcher-web-chrome_desk"
    _insert(
        datastore,
        chrome_bid,
        "web.tab.current",
        "desk",
        [(0, 10, {"url": "https://generic.test/page", "title": "generic"})],
    )
    bids = [chrome_bid]
    if dedicated:
        dedicated_bid = f"aw-watcher-web-{browser}_desk"
        _insert(
            datastore,
            dedicated_bid,
            "web.tab.current",
            "desk",
            [(0, 10, {"url": "https://dedicated.test/page", "title": "dedicated"})],
        )
        bids.append(dedicated_bid)
    if reverse:
        bids.reverse()
    params = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        bid_browsers=bids,
        classes=CLASSES,
    )
    result = query2.query(
        "test", fullDesktopQuery(params), _t(-60), _t(24 * 60), datastore
    )
    assert result["browser"]["duration"] == timedelta(seconds=600)
    by_url = {
        event["data"]["url"]: event["duration"].total_seconds()
        for event in result["browser"]["urls"]
    }
    assert by_url == (
        {"https://generic.test/page": 300, "https://dedicated.test/page": 300}
        if dedicated
        else {"https://generic.test/page": 600}
    )


@pytest.mark.parametrize(
    "browser,app_name",
    [
        ("chrome", "Archive Manager"),
        ("chrome", "Dialog"),
        ("chrome", "ChatGPT"),
        ("arc", "search"),
        ("edge", "Hedge Wars"),
        ("zen", "zenity"),
        ("firefox", "thunderbird-nightly"),
        ("safari", "Safari Books"),
    ],
)
def test_browser_patterns_leave_other_apps_out(browser, app_name):
    params = DesktopQueryParams(
        bid_window="w", bid_afk="a", bid_browsers=[f"aw-watcher-web-{browser}_desk"]
    )
    pattern = re.search(
        r'filter_keyvals_regex\(events, "app", "(.*)"\)', browserEvents(params)
    )
    assert pattern and not re.search(pattern[1], app_name)


def test_firefox_fork_with_its_own_bucket_is_counted_once(datastore):
    """Before extension 0.6.1, Zen wrote to the firefox bucket: keep that time, too."""
    _insert(
        datastore,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(0, 30, {"app": "zen"}), (30, 40, {"app": "firefox"})],
    )
    _insert(
        datastore,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 40, {"status": "not-afk"})],
    )
    bids = []
    for browser, start in [("firefox", 0), ("zen", 10)]:
        bids.append(f"aw-watcher-web-{browser}_desk")
        url = f"https://{browser}.test/"
        _insert(
            datastore, bids[-1], "web.tab.current", "desk", [(start, 40, {"url": url})]
        )
    params = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        bid_browsers=bids,
        classes=CLASSES,
    )
    result = query2.query(
        "test", fullDesktopQuery(params), _t(-60), _t(24 * 60), datastore
    )
    assert {
        e["data"]["url"]: e["duration"].total_seconds() / 60
        for e in result["browser"]["urls"]
    } == {"https://zen.test/": 20, "https://firefox.test/": 20}


def _browser_minutes(
    ds: Datastore, app: str, web: Dict[str, List[Tuple[int, int]]]
) -> Dict[str, float]:
    """Minutes per URL, with the app in front for 60 minutes and events in the given buckets"""
    _insert(
        ds, "aw-watcher-window_desk", "currentwindow", "desk", [(0, 60, {"app": app})]
    )
    _insert(
        ds, "aw-watcher-afk_desk", "afkstatus", "desk", [(0, 5, {"status": "not-afk"})]
    )
    for bid, spans in web.items():
        data = {"url": f"https://{bid}/", "audible": True}
        _insert(ds, bid, "web.tab.current", "desk", [(a, b, data) for a, b in spans])
    params = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        bid_browsers=list(web),
        classes=CLASSES,
    )
    result = query2.query("test", fullDesktopQuery(params), _t(-60), _t(24 * 60), ds)
    urls = {
        e["data"]["url"][len("https://") : -1]: e["duration"].total_seconds() / 60
        for e in result["browser"]["urls"]
    }
    # The events play sound, so all their time is active, too
    active = {m for spans in web.values() for a, b in spans for m in range(a, b)}
    expected = len(active | set(range(5))) if urls else 5
    assert result["window"]["duration"].total_seconds() / 60 == expected
    return urls


@pytest.mark.parametrize(
    "app,browser", [("firefox", "firefox"), ("mullvadbrowser.exe", "mullvad")]
)
def test_every_bucket_of_a_browser_counts_once(datastore, app, browser):
    a, b, c = (f"aw-watcher-web-{browser}_desk{x}" for x in ("", "_work", "_old"))
    web = {a: [(0, 20)], b: [(10, 30)], c: [(25, 40)]}
    assert _browser_minutes(datastore, app, web) == {a: 20, b: 10, c: 10}


@pytest.mark.parametrize(
    "app,name,generic",
    [
        ("waterfox-default", "waterfox", "firefox"),
        ("thorium.exe", "thorium", "chrome"),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_typed_in_browser_name(datastore, app, name, generic, reverse):
    """Its own bucket comes first, the generic one has what was recorded before."""
    own, old = f"aw-watcher-web-{name}_desk", f"aw-watcher-web-{generic}_desk"
    web = {own: [(20, 50)], old: [(0, 30)]}
    if reverse:
        web = dict(reversed(list(web.items())))
    assert _browser_minutes(datastore, app, web) == {own: 30, old: 20}


@pytest.mark.parametrize(
    "app,name", [("unknown", "unknown"), ("Radial", "radia"), ("Gradia", "radia")]
)
def test_typed_in_browser_name_leaves_other_apps_out(datastore, app, name):
    web = {f"aw-watcher-web-{name}_desk": [(0, 60)]}
    assert _browser_minutes(datastore, app, web) == {}


def test_all_buckets_of_a_browser_in_the_given_order():
    a, b = "aw-watcher-web-firefox_desk", "aw-watcher-web-firefox-synced-from-desk"
    c = "aw-watcher-web-chrome_desk"
    assert dict(browsersWithAllBuckets([b, c, a])) == {"firefox": [b, a], "chrome": [c]}
    # Other programs put this ID into a query, so it stays a single one
    assert dict(browsersWithBuckets([b, c, a])) == {"firefox": b, "chrome": c}


def test_custom_browsers_are_those_without_a_known_name():
    bids = [
        "aw-watcher-web-waterfox_desk",
        "aw-watcher-web-firefox_desk",
        "aw-watcher-web-waterfox-synced-from-desk",
        "aw-watcher-web-unknown_desk",
        "aw-watcher-android-web-chrome_desk",
    ]
    assert customBrowsersWithBuckets(bids) == [("waterfox", [bids[0], bids[2]])]


@pytest.mark.parametrize(
    "watcher",
    ["notchrome", "chromiumish", "search", "media", "unknown", "chrome-helper"],
)
def test_browser_bucket_alias_rejects_partial_watcher_names(watcher):
    assert (
        browsersWithBuckets([f"aw-watcher-web-{watcher}_chrome-arc-dia-helium"]) == []
    )


def test_browser_bucket_alias_hostname_not_a_browser():
    assert browsersWithBuckets(["aw-watcher-web-firefox_chromium-arc-dia-helium"]) == [
        ("firefox", "aw-watcher-web-firefox_chromium-arc-dia-helium")
    ]
    assert browsersWithBuckets(
        ["aw-watcher-web-firefox-synced-from-chromium-arc-dia-helium"]
    ) == [("firefox", "aw-watcher-web-firefox-synced-from-chromium-arc-dia-helium")]


@pytest.mark.parametrize("browser", ["chromium", "arc", "dia", "helium"])
def test_browser_bucket_alias_exact_mapping(browser):
    bid = f"aw-watcher-web-{browser}_desk"
    synced = f"aw-watcher-web-{browser}-synced-from-desk"
    assert browsersWithBuckets([bid]) == [(browser, bid)]
    assert browsersWithBuckets([synced, bid]) == [(browser, synced)]
    assert browsersWithBuckets([bid, synced]) == [(browser, bid)]


def test_browser_bucket_alias_cross_fork_precedence(datastore):
    _insert(
        datastore,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [
            (0, 5, {"app": "Chromium", "title": "generic"}),
            (5, 10, {"app": "Arc", "title": "dedicated"}),
        ],
    )
    _insert(
        datastore,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 10, {"status": "not-afk"})],
    )
    bids = ["aw-watcher-web-chrome_desk", "aw-watcher-web-arc_desk"]
    for bid, url in zip(
        bids, ["https://generic.test/page", "https://dedicated.test/page"]
    ):
        _insert(
            datastore,
            bid,
            "web.tab.current",
            "desk",
            [(0, 10, {"url": url, "title": "page"})],
        )
    params = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        bid_browsers=bids,
        classes=CLASSES,
    )
    result = query2.query(
        "test", fullDesktopQuery(params), _t(-60), _t(24 * 60), datastore
    )
    assert result["browser"]["duration"] == timedelta(seconds=600)
    assert {
        event["data"]["url"]: event["duration"].total_seconds()
        for event in result["browser"]["urls"]
    } == {"https://generic.test/page": 300, "https://dedicated.test/page": 300}


def test_explicit_empty_classes_are_not_replaced_by_server_settings(monkeypatch):
    def fail():
        raise AssertionError("classes=[] must not fetch server settings")

    monkeypatch.setattr("aw_client.queries.get_classes", fail)
    params = DesktopQueryParams(bid_window="w", bid_afk="a", classes=[])

    query = fullDesktopQuery(params)

    assert params.classes == []
    assert "categorize(events, [])" in query


@pytest.mark.parametrize("builder", ["desktop", "android", "multidevice"])
@pytest.mark.parametrize("source", ["explicit", "settings"])
def test_empty_classes_query_execution(datastore, monkeypatch, builder, source):
    def get_empty_classes():
        if source == "explicit":
            raise AssertionError("classes=[] must not fetch server settings")
        return []

    monkeypatch.setattr("aw_client.queries.get_classes", get_empty_classes)
    _insert(
        datastore,
        "aw-watcher-window_desk",
        "currentwindow",
        "desk",
        [(0, 10, {"app": "code", "title": "code"})],
    )
    _insert(
        datastore,
        "aw-watcher-afk_desk",
        "afkstatus",
        "desk",
        [(0, 10, {"status": "not-afk"})],
    )
    _insert(
        datastore,
        "aw-watcher-android_phone",
        "currentwindow",
        "phone",
        [(5, 15, {"app": "code", "title": "code"})],
    )
    hosts = multideviceHostParams(
        _buckets(datastore), classes=[] if source == "explicit" else None
    )
    if builder == "desktop":
        desktop = hosts[0]
        assert isDesktopParams(desktop)
        result = query2.query(
            "test", fullDesktopQuery(desktop), _t(0), _t(15), datastore
        )
        events = result["events"]
        assert result["window"]["duration"] == timedelta(minutes=10)
        categories = result["window"]["cat_events"]
        assert len(categories) == 1
        assert categories[0]["data"]["$category"] == ["Uncategorized"]
        assert _minutes(categories) == pytest.approx(10)
    else:
        fragment = (
            canonicalMultideviceEvents(hosts)
            if builder == "multidevice"
            else canonicalEvents(hosts[1])
        )
        events = _run(datastore, fragment + "\nRETURN = events;")
    assert events
    assert all(e["data"]["$category"] == ["Uncategorized"] for e in events)
    assert _minutes(events) == pytest.approx(15 if builder == "multidevice" else 10)
    _assert_no_overlap(events)


def test_always_active_pattern_ending_in_backslash_parses(datastore):
    """A trailing backslash used to escape the closing quote of the pattern."""
    desktop = DesktopQueryParams(
        bid_window="aw-watcher-window_desk",
        bid_afk="aw-watcher-afk_desk",
        classes=CLASSES,
        always_active_pattern=r"C:\\",
    )
    _insert(
        datastore,
        desktop.bid_window,
        "currentwindow",
        "desk",
        [(0, 10, {"app": "C:\\", "title": "C:\\"})],
    )
    _insert(
        datastore,
        desktop.bid_afk,
        "afkstatus",
        "desk",
        [(-30, -20, {"status": "afk"})],
    )
    events = _run(datastore, canonicalEvents(desktop) + "\nRETURN = events;")
    assert _minutes(events) == pytest.approx(10)
