"""Regressions for examples/merge_buckets.py hostname-change recovery.

The example must copy source events without their IDs so Python backends
insert instead of replace, then verify destination content before deleting
the source. These tests drive the actual example main over real aw-core
datastores with an in-process client adapter (no HTTP server).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.storages import MemoryStorage, PeeweeStorage, SqliteStorage
from aw_datastore.storages.abstract import AbstractStorage

T0 = datetime(2026, 10, 1, tzinfo=timezone.utc)
STORAGES: list[type[AbstractStorage]] = [MemoryStorage, SqliteStorage, PeeweeStorage]


def _load_merge():
    path = Path(__file__).resolve().parents[1] / "examples" / "merge_buckets.py"
    spec = importlib.util.spec_from_file_location("merge_buckets_example", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


merge = _load_merge()


def _storage_kwargs(storage: type[AbstractStorage], tmp_path: Path) -> dict:
    if storage is MemoryStorage:
        return {}
    return {"filepath": str(tmp_path / "probe.db")}


def _seed(ds: Datastore) -> None:
    for bid in ("source", "destination"):
        ds.create_bucket(bid, "currentwindow", "probe", "host")
    for i in range(2):
        ds["source"].insert(
            Event(
                timestamp=T0 + timedelta(minutes=i),
                duration=30,
                data={"title": f"source-{i}"},
            )
        )
        ds["destination"].insert(
            Event(
                timestamp=T0 + timedelta(hours=1, minutes=i),
                duration=30,
                data={"title": f"destination-{i}"},
            )
        )


class StorageClient:
    """Mirrors ActivityWatchClient.insert_events' JSON roundtrip into a datastore."""

    def __init__(self, ds: Datastore):
        self.ds = ds
        self.insert_calls = 0
        self.fail_insert = False
        self.noop_insert = False

    def get_buckets(self):
        return self.ds.buckets()

    def get_events(self, bid: str) -> list[Event]:
        return self.ds[bid].get()

    def insert_events(self, bid: str, events: list[Event]):
        self.insert_calls += 1
        if self.fail_insert:
            raise OSError("synthetic write rejection")
        if self.noop_insert:
            return None
        self.ds[bid].insert([Event(**event.to_json_dict()) for event in events])
        return None

    def delete_bucket(self, bid: str, force: bool = False) -> None:
        self.ds.delete_bucket(bid)


def _run_main(
    client: StorageClient, answers: Iterator[str], refused: bool = False
) -> str:
    """Run the script. A merge it refused has to end with status 1."""
    out = io.StringIO()
    ends = pytest.raises(SystemExit) if refused else contextlib.nullcontext()
    with patch("sys.argv", ["merge_buckets.py"]), patch.object(
        merge.aw_client, "ActivityWatchClient", lambda **kwargs: client
    ), patch(
        "builtins.input", side_effect=lambda *args: next(answers)
    ), contextlib.redirect_stdout(
        out
    ), ends as exited:
        merge.main()
    if refused:
        assert exited is not None and exited.value.code == 1
    return out.getvalue()


@pytest.mark.parametrize("storage", STORAGES)
def test_merge_preserves_both_histories_then_deletes_source(storage, tmp_path):
    ds = Datastore(storage, testing=True, **_storage_kwargs(storage, tmp_path))
    _seed(ds)
    source_ids_before = {event.id for event in ds["source"].get()}
    client = StorageClient(ds)
    output = _run_main(client, iter(["source", "destination", "y", "y"]))
    after = ds["destination"].get()
    titles = sorted(event.data["title"] for event in after)
    assert titles == [
        "destination-0",
        "destination-1",
        "source-0",
        "source-1",
    ]
    assert len(after) == 4
    assert "Operation complete" in output
    assert "source" not in ds.buckets()
    copied = [
        event for event in after if str(event.data["title"]).startswith("source-")
    ]
    assert source_ids_before
    assert {event.id for event in copied}.isdisjoint(source_ids_before)
    assert all(event.id is not None for event in after)


@pytest.mark.parametrize("storage", STORAGES)
def test_overlap_aborts_without_insert_or_delete(storage, tmp_path):
    ds = Datastore(storage, testing=True, **_storage_kwargs(storage, tmp_path))
    _seed(ds)
    overlapping = Event(
        timestamp=T0 + timedelta(hours=1),
        duration=30,
        data={"title": "overlap"},
    )
    ds["source"].insert(overlapping)
    client = StorageClient(ds)
    _run_main(client, iter(["source", "destination"]), refused=True)
    assert client.insert_calls == 0
    assert "source" in ds.buckets()
    assert len(ds["destination"].get()) == 2


@pytest.mark.parametrize("storage", STORAGES)
def test_insert_failure_retains_source(storage, tmp_path):
    ds = Datastore(storage, testing=True, **_storage_kwargs(storage, tmp_path))
    _seed(ds)
    client = StorageClient(ds)
    client.fail_insert = True
    output = _run_main(client, iter(["source", "destination", "y"]), refused=True)
    assert (
        "source bucket retained" in output.lower()
        or "insertion failed" in output.lower()
    )
    assert "source" in ds.buckets()
    assert len(ds["source"].get()) == 2
    assert len(ds["destination"].get()) == 2
    assert "Bucket deleted" not in output


@pytest.mark.parametrize("storage", STORAGES)
def test_unverified_insert_retains_source(storage, tmp_path):
    ds = Datastore(storage, testing=True, **_storage_kwargs(storage, tmp_path))
    _seed(ds)
    client = StorageClient(ds)
    client.noop_insert = True
    output = _run_main(client, iter(["source", "destination", "y"]), refused=True)
    assert "source" in ds.buckets()
    assert len(ds["destination"].get()) == 2
    assert "Bucket deleted" not in output
    assert "Operation complete" not in output


class RunningWatcherClient(StorageClient):
    """A watcher extends the newest destination event while the script runs."""

    def insert_events(self, bid: str, events: list[Event]):
        newest = self.ds[bid].get(limit=1)[0]
        newest.duration += timedelta(seconds=5)
        self.ds[bid].replace_last(newest)
        super().insert_events(bid, events)


@pytest.mark.parametrize("storage", STORAGES)
def test_merges_into_the_bucket_a_watcher_is_writing_to(storage, tmp_path):
    ds = Datastore(storage, testing=True, **_storage_kwargs(storage, tmp_path))
    _seed(ds)
    client = RunningWatcherClient(ds)
    output = _run_main(client, iter(["source", "destination", "y", "y"]))
    assert "Operation complete" in output
    assert "source" not in ds.buckets()
    assert len(ds["destination"].get()) == 4


@pytest.mark.parametrize("already_copied", [1, 2])
@pytest.mark.parametrize("storage", STORAGES)
def test_run_again_copies_only_what_is_missing(storage, already_copied, tmp_path):
    ds = Datastore(storage, testing=True, **_storage_kwargs(storage, tmp_path))
    _seed(ds)
    copies = merge.copy_events_without_ids(ds["source"].get())
    ds["destination"].insert(copies[:already_copied])
    client = StorageClient(ds)
    output = _run_main(client, iter(["source", "destination", "y", "y"]))
    titles = sorted(event.data["title"] for event in ds["destination"].get())
    assert titles == ["destination-0", "destination-1", "source-0", "source-1"]
    assert "Operation complete" in output
    assert "source" not in ds.buckets()


def test_lost_destination_event_retains_source(tmp_path):
    ds = Datastore(MemoryStorage, testing=True)
    _seed(ds)

    class LosesOldest(StorageClient):
        def insert_events(self, bid: str, events: list[Event]):
            super().insert_events(bid, events)
            oldest = min(
                (e for e in ds[bid].get() if e.data["title"] == "destination-0"),
                key=lambda e: e.timestamp,
            )
            deleted = ds[bid].delete(oldest.id)
            assert deleted

    output = _run_main(
        LosesOldest(ds), iter(["source", "destination", "y"]), refused=True
    )
    assert "source bucket retained" in output
    assert "source" in ds.buckets()


def test_run_again_when_source_events_overlap_each_other():
    """AFK buckets can hold two events with the same start (aw-watcher-afk#61)."""
    ds = Datastore(MemoryStorage, testing=True)
    _seed(ds)
    longer = Event(timestamp=T0, duration=40, data={"title": "source-0"})
    ds["source"].insert(longer)
    ds["destination"].insert(merge.copy_events_without_ids([longer]))
    output = _run_main(StorageClient(ds), iter(["source", "destination", "y", "y"]))
    assert "Operation complete" in output
    assert len(ds["destination"].get()) == 5


@pytest.mark.parametrize("written_before_answer, copied", [(3, 0), (4, 2)])
def test_source_still_being_written_is_not_deleted(written_before_answer, copied):
    ds = Datastore(MemoryStorage, testing=True)
    _seed(ds)

    def answers():
        for number, answer in enumerate(["source", "destination", "y", "y"], 1):
            if number == written_before_answer:
                later = T0 + timedelta(hours=2)
                ds["source"].insert(Event(timestamp=later, duration=1, data={"a": 1}))
            yield answer

    output = _run_main(StorageClient(ds), answers(), refused=True)
    assert "still writing to the source" in output
    assert len(ds["source"].get()) == 3
    assert len(ds["destination"].get()) == 2 + copied


@pytest.mark.parametrize("ended_ago, deleted", [(5, False), (110, False), (130, True)])
def test_source_with_a_recent_event_is_not_deleted(ended_ago, deleted):
    """A watcher holds its latest heartbeats back, so no read shows them yet."""
    ds = Datastore(MemoryStorage, testing=True)
    _seed(ds)
    start = datetime.now(timezone.utc) - timedelta(seconds=ended_ago + 60)
    ds["source"].insert(Event(timestamp=start, duration=60, data={"title": "live"}))
    client = StorageClient(ds)
    output = _run_main(
        client, iter(["source", "destination", "y", "y"]), refused=not deleted
    )
    assert ("source" not in ds.buckets()) == deleted
    assert ("still writing to the source" in output) != deleted
    assert client.insert_calls == int(deleted)


@pytest.mark.parametrize("change", ["removed", "shortened", "other data"])
@pytest.mark.parametrize("copied_before", [False, True])
def test_damaged_newest_destination_event_retains_source(change, copied_before):
    ds = Datastore(MemoryStorage, testing=True)
    _seed(ds)
    if copied_before:
        # The newest event is in both buckets, as after an earlier run.
        both = Event(
            timestamp=T0 + timedelta(hours=2), duration=30, data={"title": "x"}
        )
        for bucket in ("source", "destination"):
            ds[bucket].insert(merge.copy_events_without_ids([both]))

    class DamagesNewest(StorageClient):
        def insert_events(self, bid: str, events: list[Event]):
            newest = ds[bid].get(limit=1)[0]
            if change == "removed":
                ds[bid].delete(newest.id)
            elif change == "shortened":
                newest.duration = timedelta(seconds=1)
                ds[bid].replace_last(newest)
            else:
                newest.data = {"title": "changed"}
                ds[bid].replace_last(newest)
            super().insert_events(bid, events)

    output = _run_main(
        DamagesNewest(ds), iter(["source", "destination", "y"]), refused=True
    )
    assert "source bucket retained" in output
    assert "source" in ds.buckets()


@pytest.mark.parametrize("grown", [0, 1])
@pytest.mark.parametrize("lost", [False, True])
def test_two_newest_destination_events_with_the_same_start(grown, lost):
    """Either can be the one a watcher extends, but none may disappear."""
    start = T0 + timedelta(hours=2)
    before = [Event(timestamp=start, duration=d, data={"a": 1}) for d in (10, 40)]
    after = merge.copy_events_without_ids(before)
    after[grown].duration += timedelta(seconds=5)
    if lost:
        del after[1 - grown]
    assert merge.is_preserved(before, [], after) != lost
    assert merge.is_preserved(before[::-1], [], after) != lost


def test_without_counts_equal_events():
    event = Event(timestamp=T0, duration=1, data={"title": "twice"})
    assert merge.without([event, event], [event]) == [event]
    assert merge.without([event], [event, event]) == []


def test_without_is_fast_enough_for_years_of_events():
    events = [
        Event(timestamp=T0 + timedelta(seconds=i), duration=1, data={"title": "t"})
        for i in range(50_000)
    ]
    started = time.monotonic()
    assert merge.without(events, events[::-1]) == []
    assert time.monotonic() - started < 20  # comparing in pairs takes minutes


def test_copy_events_without_ids_does_not_mutate_callers():
    original = Event(
        id=7,
        timestamp=T0,
        duration=30,
        data={"title": "keep"},
    )
    copies = merge.copy_events_without_ids([original])
    assert original.id == 7
    assert original.data["title"] == "keep"
    assert len(copies) == 1
    assert copies[0].id is None
    assert copies[0] == original  # content equality ignores id
    copies[0].data["title"] = "changed"
    assert original.data["title"] == "keep"
