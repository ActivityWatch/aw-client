import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import List, Sequence

import aw_client
from aw_core.models import Event
from aw_transform.filter_period_intersect import _intersecting_eventpairs

# Watchers send what they record only every 10 seconds, the browser extension
# every minute. A bucket whose last event is newer than this may be in use.
QUIET = timedelta(minutes=2)


def copy_events_without_ids(events: Sequence[Event]) -> List[Event]:
    """Return insertable copies that do not carry source IDs.

    Caller objects and their data dicts are left unchanged. Python backends
    treat a set ID as replace/upsert, which is how hostname-change merges lose
    or overwrite destination history.
    """
    copies: List[Event] = []
    for event in events:
        copies.append(
            Event(
                timestamp=event.timestamp,
                duration=event.duration,
                data=dict(event.data),
            )
        )
    return copies


def without(events: Sequence[Event], others: Sequence[Event]) -> List[Event]:
    """The events that have no counterpart in others (IDs ignored)."""

    def key(event: Event):
        data = json.dumps(event.data, sort_keys=True)
        return event.timestamp, event.duration, data

    counterparts = Counter(map(key, others))
    rest = []
    for event in events:
        if counterparts[key(event)]:
            counterparts[key(event)] -= 1
        else:
            rest.append(event)
    return rest


def still_written_to(aw, bucket_id: str, events: Sequence[Event]) -> bool:
    """Whether the bucket has changed since its events were read, or may soon."""
    now = datetime.now(timezone.utc)
    current = aw.get_events(bucket_id)
    recent = any(abs(now - (e.timestamp + e.duration)) < QUIET for e in current)
    if not recent and not without(current, events):
        return False
    print("A watcher is still writing to the source bucket, or was until just now;")
    print("source bucket retained.")
    print("If that is the old name, restart ActivityWatch, wait two minutes and")
    print("run this again.")
    print("If it is the name in use now, make it the destination.")
    print("Exiting")
    return True


def is_preserved(before: List[Event], copied: List[Event], after: List[Event]) -> bool:
    """Whether after has all events of before and copied.

    A running watcher keeps extending the newest event of before, so that one may
    have become longer. If several start last, it can be any one of them.
    """
    expected = before + copied
    missing = without(expected, after)
    if not missing:
        return True
    if len(missing) > 1 or not before:
        return False
    old = missing[0]
    return old.timestamp == max(event.timestamp for event in before) and any(
        event.timestamp == old.timestamp
        and event.data == old.data
        and event.duration >= old.duration
        for event in without(after, expected)
    )


def main():
    """
    Inserts all events from one bucket into another bucket, after checking for
    overlap (which you shouldn't have if it was caused by a changing hostname).

    Useful to fix duplicate buckets caused by a changing hostname, as in this issue:
      https://github.com/ActivityWatch/activitywatch/issues/454

    ActivityWatch has to be running. If an earlier run stopped halfway, run it
    again: events that are in the destination already are not copied twice.
    """
    parser = argparse.ArgumentParser(
        description="Move all events from one bucket into another"
    )
    parser.add_argument(
        "--testing", action="store_true", help="use the testing server (port 5666)"
    )
    args = parser.parse_args()
    aw = aw_client.ActivityWatchClient(testing=args.testing)

    buckets = aw.get_buckets()
    print("Available bucket IDs:")
    print()
    for id in buckets.keys():
        print(id)
    print()

    src_id = input("Source bucket ID (the old name): ")
    dest_id = input("Destination bucket ID (the name in use now): ")
    if src_id == dest_id:
        print("That is the same bucket twice, exiting.")
        sys.exit(1)

    src_events = aw.get_events(src_id)
    print(f"✓ src events: {len(src_events)}")
    dest_events = aw.get_events(dest_id)
    print(f"✓ dest events: {len(dest_events)}")

    to_copy = without(src_events, dest_events)
    if len(to_copy) < len(src_events):
        print(
            f"{len(src_events) - len(to_copy)} source events are in the "
            "destination already, they will not be copied again"
        )

    print("Checking overlap...")
    overlaps = list(_intersecting_eventpairs(to_copy, without(dest_events, src_events)))
    if overlaps:
        total_duration_src = sum((e.duration for e in src_events), timedelta())
        total_overlap = sum((tp.duration for _, _, tp in overlaps), timedelta())
        print(
            f"Buckets had overlap ({total_overlap} out of {total_duration_src}), can't safely merge, exiting."
        )
        sys.exit(1)
    print("No overlap detected, continuing...")

    print("You want to merge these two buckets:")
    print(f" - {src_id}")
    print(f" - {dest_id}")
    print(
        "WARNING: you should backup/export the buckets before attempting this operation"
    )
    if input("Does that look right? (y/n): ") != "y":
        print("Aborting")
        sys.exit(1)

    # Before copying: an event that grows after it was copied would count as
    # overlap in the next run.
    if still_written_to(aw, src_id, src_events):
        sys.exit(1)

    if to_copy:
        print("Inserting source events into destination bucket...")
        try:
            # Python bulk insert returns None on success; that is not a failure.
            aw.insert_events(dest_id, copy_events_without_ids(to_copy))
        except Exception as exc:
            print(f"Insertion failed ({exc}); source bucket retained")
            print("Exiting")
            sys.exit(1)

    if not is_preserved(dest_events, to_copy, aw.get_events(dest_id)):
        print(
            "Destination does not contain original events plus copied source "
            "events; source bucket retained"
        )
        print("Exiting")
        sys.exit(1)

    print("Operation complete")
    if input("Do you want to delete the source bucket? (y/n): ") == "y":
        if still_written_to(aw, src_id, src_events):
            sys.exit(1)
        aw.delete_bucket(src_id, force=True)
        print("Bucket deleted")

    print("Exiting")


if __name__ == "__main__":
    main()
