"""
Load ActivityWatch data into a dataframe, and export as CSV.

Uses your own categories, and counts a browser tab that plays sound as active
time, like the Activity page does.
"""

import os
import socket
from datetime import datetime, timedelta, timezone
from typing import Any, List

import iso8601
import pandas as pd
from aw_client import ActivityWatchClient
from aw_client.classes import default_classes, get_classes
from aw_client.queries import DesktopQueryParams, canonicalEvents


def categories() -> Any:
    """The categories you have set up, or the default ones"""
    try:
        return get_classes()
    except TypeError:  # aw-client 0.5.15, as long as you haven't saved any
        return default_classes


def browser_buckets(aw: ActivityWatchClient, hostname: str) -> List[str]:
    buckets = [b for b in aw.get_buckets().values() if b["type"] == "web.tab.current"]
    own = [b["id"] for b in buckets if b.get("hostname") == hostname]
    # Older versions of the browser extension didn't know the computer's name.
    # Same rule as the Activity page: only when no bucket has this computer's.
    return own or [b["id"] for b in buckets if b.get("hostname") == "unknown"]


def build_query(aw: ActivityWatchClient) -> str:
    hostname = "fakedata" if os.getenv("CI") else socket.gethostname()
    canonicalQuery = canonicalEvents(
        DesktopQueryParams(
            bid_window=f"aw-watcher-window_{hostname}",
            bid_afk=f"aw-watcher-afk_{hostname}",
            classes=categories(),
            bid_browsers=browser_buckets(aw, hostname),
        )
    )
    return f"""
    {canonicalQuery}
    RETURN = {{"events": events}};
    """


def main() -> None:
    now = datetime.now(tz=timezone.utc)
    td30d = timedelta(days=30)

    aw = ActivityWatchClient()
    print("Querying...")
    query = build_query(aw)
    data = aw.query(query, [(now - td30d, now)])

    events = [
        {
            "timestamp": e["timestamp"],
            "duration": timedelta(seconds=e["duration"]),
            **e["data"],
        }
        for e in data[0]["events"]
    ]

    for e in events:
        e["$category"] = " > ".join(e["$category"])

    df = (
        pd.json_normalize(events)
        if events
        else pd.DataFrame(columns=["timestamp", "duration", "$category"])
    )
    df["timestamp"] = pd.to_datetime(
        df["timestamp"].apply(iso8601.parse_date), utc=True
    )
    df["duration"] = pd.to_timedelta(df["duration"])
    df.set_index("timestamp", inplace=True)

    print(df)

    answer = input("Do you want to export to CSV? (y/N): ")
    if answer == "y":
        filename = "output.csv"
        df.to_csv(filename)
        print(f"Wrote to {filename}")


if __name__ == "__main__":
    main()
