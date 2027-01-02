"""
Interactive script to redact sensitive data.

Shows what it would change; add --wet to change it. With --field, only that
part of an event is searched and replaced. To remove every window and page title
and web address, but keep the apps and times:

    python3 redact_sensitive.py --field title --field url

and answer "*", "regex" and "." (a dot matches any text). Turn off the recording
of titles first, or new ones keep coming in:
https://docs.activitywatch.net/en/latest/features/filtering-data.html
That page also says how to remove the old text from the database file.

Back up/export your history before running with --wet; deletes cannot be undone.

Wet runs replace each matching event by inserting the redacted copy first
(with no ID, so the server assigns a new one) and only then deleting the
original. If the insert fails the original is left untouched; if the delete
fails after a successful insert the original remains next to its redacted copy
and the script stops, so no history is lost either way, but you must delete
the leftover original yourself.

The preview prints raw before-values, including sensitive data. Terminal output
and captured logs are NOT sanitized.

Issues/improvements:
 - If an event matches the sensitive string, only the sensitive field will be redacted (so if the title matches but not the URL, the URL will remain unredacted)
 - One might not want to redact to the non-informative 'REDACTED', but instead to a string with secret meaning.

"""

import argparse
import io
import re
import sys
from copy import deepcopy
from typing import (
    cast,
    List,
    Optional,
    Pattern,
    Set,
    Union,
)

from aw_client import ActivityWatchClient
from aw_core import Event

aw: ActivityWatchClient

REDACTED = "REDACTED"
DRYRUN = True


def main():
    parser = argparse.ArgumentParser(
        description="Redact sensitive data.", allow_abbrev=False
    )
    parser.add_argument(
        "--wet", action="store_true", help="change the events, not only show them"
    )
    parser.add_argument(
        "--field",
        action="append",
        metavar="NAME",
        help="only search and replace this field, such as title or url (can be repeated)",
    )
    parser.add_argument(
        "--testing", action="store_true", help="use the server in testing mode"
    )
    args = parser.parse_args()

    # A title with a character the terminal can't show must not stop a run halfway
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="backslashreplace")

    global DRYRUN
    DRYRUN = not args.wet

    global aw
    aw = ActivityWatchClient("redact-sensitive", testing=args.testing)

    buckets = aw.get_buckets()
    print("Buckets: ")
    print("\n".join([" - " + bid for bid in buckets.keys()]) + "\n")

    bid_to_redact = input(
        "In which bucket are the events you want to redact? (* for all): "
    )
    assert bid_to_redact == "*" or bid_to_redact in buckets, "Not a valid option"

    regex_or_string = input(
        "Do you want to search by regex or string? (regex/string): "
    )
    assert regex_or_string in ["regex", "string"], "Not a valid option"

    print("\nNOTE: Matching is not case sensitive!")
    pattern: Union[str, Pattern]
    if regex_or_string == "string":
        pattern = input("Enter a string indicating sensitive content: ").lower()
    else:
        pattern = re.compile(
            input("Enter a regex indicating sensitive content: "), re.IGNORECASE
        )

    print("")
    if DRYRUN:
        print(
            "NOTE: Performing a dry run, no events will be modified. Run with --wet to modify events."
        )
    else:
        print(
            "WARNING: Note that this performs an operation that cannot be undone. We strongly recommend that you backup/export your data before proceeding."
        )
    print(
        "WARNING: Preview prints raw sensitive values; captured logs are not sanitized."
    )
    input("Press ENTER to continue, or Ctrl-C to abort")

    if bid_to_redact == "*":
        for bucket_id in buckets.keys():
            if bucket_id.startswith("aw-watcher-afk"):
                continue
            _redact_bucket(bucket_id, pattern, args.field)
    else:
        _redact_bucket(bid_to_redact, pattern, args.field)


def _redact_bucket(
    bucket_id: str, pattern: Union[str, Pattern], fields: Optional[List[str]] = None
):
    print(f"\nChecking bucket: {bucket_id}")

    global aw
    events = aw.get_events(bucket_id, limit=-1)
    sensitive_ids = _find_sensitive(events, pattern, fields)
    print(f"Found {len(sensitive_ids)} sensitive events")

    names = {name for e in events for name in e.data}
    missing = [field for field in fields or [] if field not in names]
    if names and missing:
        print(f"No {' or '.join(missing)} here, only: {', '.join(sorted(names))}")

    if not sensitive_ids:
        return

    yes_redact = input(
        f"Do you want to replace all the matching strings with '{REDACTED}'? (y/N): "
    )
    if yes_redact.strip().lower() not in ("y", "yes"):
        print("Left as it is")
    else:
        # Read again: the newest event may have grown while the question waited.
        # It comes first, so it is replaced before it can grow much more.
        events = aw.get_events(bucket_id, limit=-1)
        sensitive_ids = _find_sensitive(events, pattern, fields)
        for e in events:
            if e.id in sensitive_ids:
                e_before = e
                e = _redact_event(e, pattern, fields)
                print(f"\nData before: {e_before.data}")
                print(f"Data after:  {e.data}")

                if DRYRUN:
                    print("DRYRUN, preview only; no events modified")
                else:
                    _replace_event(bucket_id, e_before, e)
                    print("Redacted event")


def _replace_event(bucket_id: str, original: Event, redacted: Event) -> None:
    """Insert the redacted copy, then delete the original (never the reverse)."""
    redacted = deepcopy(redacted)
    redacted.id = None  # fresh ID: re-inserting an existing ID is backend-dependent
    aw.insert_event(bucket_id, redacted)  # on failure the original is untouched
    try:
        aw.delete_event(bucket_id, cast(int, original.id))
    except Exception:
        print(
            f"ERROR: inserted the redacted copy but could not delete original "
            f"event {original.id} in {bucket_id}; delete it manually."
        )
        raise


def _is_sensitive(
    name: str, value: object, pattern: Union[str, Pattern], fields: Optional[List[str]]
) -> bool:
    """Whether this part of an event is to be replaced, and isn't yet."""
    if not isinstance(value, str) or value == REDACTED:
        return False
    if fields and name not in fields:
        return False
    if isinstance(pattern, str):
        return pattern in value.lower()
    return pattern.search(value) is not None


def _check_event(
    e: Event, pattern: Union[str, Pattern], fields: Optional[List[str]] = None
) -> bool:
    return any(_is_sensitive(k, v, pattern, fields) for k, v in e.data.items())


def _redact_event(
    e: Event, pattern: Union[str, Pattern], fields: Optional[List[str]] = None
) -> Event:
    e = deepcopy(e)
    for k, v in e.data.items():
        if _is_sensitive(k, v, pattern, fields):
            e.data[k] = REDACTED
    return e


def _find_sensitive(
    el: List[Event],
    pattern: Union[str, Pattern],
    fields: Optional[List[str]] = None,
) -> Set:
    return {e.id for e in el if _check_event(e, pattern, fields)}


if __name__ == "__main__":
    main()
