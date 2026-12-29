import argparse
import json
from collections import Counter
from datetime import timedelta
from typing import List, Sequence

import aw_client
from aw_core.models import Event
from aw_transform.filter_period_intersect import _intersecting_eventpairs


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
    """Whether the bucket has changed since its events were read."""
    if not without(aw.get_events(bucket_id), events):
        return False
    print("A watcher is still writing to the source bucket; source bucket retained.")
    print("If that is the old name, restart ActivityWatch and run this again.")
    print("If it is the name in use now, make it the destination.")
    print("Exiting")
    return True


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
        exit(1)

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
        exit(1)
    print("No overlap detected, continuing...")

    print("You want to merge these two buckets:")
    print(f" - {src_id}")
    print(f" - {dest_id}")
    print(
        "WARNING: you should backup/export the buckets before attempting this operation"
    )
    if input("Does that look right? (y/n): ") != "y":
        print("Aborting")
        exit(1)

    # Before copying: an event that grows after it was copied would count as
    # overlap in the next run.
    if still_written_to(aw, src_id, src_events):
        return

    if to_copy:
        print("Inserting source events into destination bucket...")
        try:
            # Python bulk insert returns None on success; that is not a failure.
            aw.insert_events(dest_id, copy_events_without_ids(to_copy))
        except Exception as exc:
            print(f"Insertion failed ({exc}); source bucket retained")
            print("Exiting")
            return

    # A running watcher keeps extending the newest event, so that one may differ.
    dest_events.sort(key=lambda event: event.timestamp)
    after = aw.get_events(dest_id)
    if without(dest_events[:-1] + to_copy, after):
        print(
            "Destination does not contain original events plus copied source "
            "events; source bucket retained"
        )
        print("Exiting")
        return

    print("Operation complete")
    if input("Do you want to delete the source bucket? (y/n): ") == "y":
        if still_written_to(aw, src_id, src_events):
            return
        aw.delete_bucket(src_id, force=True)
        print("Bucket deleted")

    print("Exiting")


if __name__ == "__main__":
    main()
