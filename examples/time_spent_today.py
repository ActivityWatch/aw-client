"""
Prints how long you have been active at this computer today, since midnight.

Counts what "Time active" on the Activity page counts: the time you used the keyboard or mouse, the time
the browser in front played sound (a video or a call, needs the browser extension), and the apps that
you set as always active. The two can differ: this also counts active time for which no window was
recorded, and a day on that page starts at 04:00, unless you changed it in the settings.

aw-client 0.5.15 doesn't know all browsers by name, for example Brave on macOS and Edge on Linux. With
the newest one their sound counts, too:

  $ pip install "aw-client @ https://github.com/ActivityWatch/aw-client/archive/master.zip"

For a program in another language, add print(query) at the end to see the query for your browsers.
"""

import socket
import sys
from datetime import datetime, time, timedelta, timezone
from typing import Dict, List, Optional

from aw_client import ActivityWatchClient
from aw_client.queries import DesktopQueryParams, browserEvents, escape_doublequote


def browser_buckets(buckets: Dict[str, dict], hostname: str) -> List[str]:
    browsers = [b for b in buckets.values() if b["type"] == "web.tab.current"]
    # A browser can have an old bucket, too. aw-client 0.5.15 reads only the first one.
    # aw-server calls the time of the last event last_updated, aw-server-rust metadata.end.
    browsers.sort(
        key=lambda b: b.get("last_updated") or b.get("metadata", {}).get("end") or "",
        reverse=True,
    )
    own = [b["id"] for b in browsers if b.get("hostname") == hostname]
    # Older versions of the browser extension didn't know the computer's name.
    # Same rule as the Activity page: only when no bucket has this computer's.
    return own or [b["id"] for b in browsers if b.get("hostname") == "unknown"]


def active_time_query(
    bid_afk: str,
    bid_window: Optional[str],
    browsers: List[str],
    always_active: Optional[str],
) -> str:
    # The name of the computer is in the names of the buckets, and can have a quote in it
    bid_afk = escape_doublequote(bid_afk)
    bid_window = escape_doublequote(bid_window or "")
    browsers = [escape_doublequote(bid) for bid in browsers]
    params = DesktopQueryParams(
        bid_window=bid_window, bid_afk=bid_afk, bid_browsers=browsers
    )
    windows = f'flood(query_bucket("{bid_window}"))' if bid_window else "[]"
    query = f"""
    events = {windows};
    active = flood(query_bucket("{bid_afk}"));
    active = filter_keyvals(active, "status", ["not-afk"]);
    {browserEvents(params)}
    audible = filter_keyvals(browser_events, "audible", [true]);
    active = period_union(active, audible);
    """
    if always_active:
        # A backslash at the end would escape the closing quote; an empty group changes nothing else
        closed = (
            always_active + "(?:)" if always_active.endswith("\\") else always_active
        )
        pattern = escape_doublequote(closed)
        for key in ("app", "title"):
            query += f"""
    always_active = filter_keyvals_regex(events, "{key}", "{pattern}");
    active = period_union(active, always_active);
    """
    return query + "RETURN = sum_durations(active);"


if __name__ == "__main__":
    hostname = socket.gethostname()

    now = datetime.now(timezone.utc)
    today = now.astimezone().date()
    daystart = datetime.combine(today, time()).astimezone(timezone.utc)

    awc = ActivityWatchClient("testclient")
    buckets = awc.get_buckets()
    bid_afk, bid_window = f"aw-watcher-afk_{hostname}", f"aw-watcher-window_{hostname}"
    if bid_afk not in buckets:
        sys.exit(f"No data from aw-watcher-afk on a computer named {hostname!r}")

    always_active = awc.get_setting("always_active_pattern")
    query = active_time_query(
        bid_afk,
        bid_window if bid_window in buckets else None,
        browser_buckets(buckets, hostname),
        str(always_active) if always_active else None,
    )
    [seconds] = awc.query(query, [(daystart, now)])
    print(f"Total time spent on computer today: {timedelta(seconds=round(seconds))}")
