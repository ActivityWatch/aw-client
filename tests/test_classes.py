"""What the default categories say about common apps and sites."""

from datetime import datetime, timedelta, timezone

import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages import MemoryStorage
from aw_query import query as run_query

from aw_client.classes import default_classes
from aw_client.queries import DesktopQueryParams, canonicalEvents

START = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


# Not named "app": pytest-flask, installed next to this in the bundle's tests,
# takes that name for its own fixture.
@pytest.mark.parametrize(
    "program, title, category",
    [
        ("Code", "main.py - Visual Studio Code", ["Work", "Programming"]),
        ("kitty", "~", ["Work", "Programming"]),
        ("firefox", "aw-client", ["Work", "Programming", "ActivityWatch"]),
        ("EXCEL.EXE", "Budget", ["Work"]),
        ("figma-linux", "Logo – Figma", ["Work", "Image"]),
        ("firefox", "Netflix", ["Media", "Video"]),
        ("zoom", "Meeting", ["Comms", "IM"]),
        # Only part of a word, so not Vim, Kate and ActivityWatch.
        ("firefox", "vimeo.com", ["Uncategorized"]),
        ("firefox", "skateboards", ["Uncategorized"]),
        ("firefox", "law-abiding", ["Uncategorized"]),
    ],
)
def test_default_categories(program, title, category):
    """Through a real query, as the patterns are escaped on the way there."""
    datastore = Datastore(MemoryStorage, testing=True)
    for bucket_id, data in {
        "window": {"app": program, "title": title},
        "afk": {"status": "not-afk"},
    }.items():
        datastore.create_bucket(bucket_id, "test", "test", "desk").insert(
            Event(timestamp=START, duration=timedelta(minutes=5), data=data)
        )
    params = DesktopQueryParams(
        bid_window="window", bid_afk="afk", classes=default_classes
    )
    query = canonicalEvents(params) + "\nRETURN = events;"

    events = run_query("test", query, START, START + timedelta(hours=1), datastore)

    assert [event.data["$category"] for event in events] == [category]
