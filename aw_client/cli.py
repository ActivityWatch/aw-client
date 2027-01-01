#!/usr/bin/env python3

import json
import logging
import math
import textwrap

from datetime import datetime, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

import click
from aw_core import Event
from tabulate import tabulate

import aw_client

from . import queries
from .classes import get_classes
from .queries import _bucket_hostname
from .summary import build_summary, find_browser_buckets, format_summary

now = datetime.now(timezone.utc)
td1day = timedelta(days=1)
td1yr = timedelta(days=365)

logger = logging.getLogger(__name__)


class _Context:
    client: aw_client.ActivityWatchClient


def _validate_request_timeout(
    ctx: click.Context, param: click.Parameter, value: Optional[float]
) -> Optional[float]:
    """Reject non-finite/non-positive values at parse time, not in the client.

    Click's FloatRange(min=0, min_open=True) accepts ``inf`` and ``nan``; the
    client's _validate_timeout would then raise inside the group callback,
    surfacing as an uncaught traceback instead of a usage error.
    """
    if value is not None and (not math.isfinite(value) or value <= 0):
        raise click.BadParameter("must be a finite number greater than zero")
    return value


@click.group(
    help="CLI utility for aw-client to aid in interacting with the ActivityWatch server"
)
@click.option(
    "--host",
    default=None,
    help="Address of host (default: profile config)",
)
@click.option(
    "--port",
    default=None,
    type=int,
    help="Port to use (default: profile config, 5600 / 5666)",
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Verbosity",
)
@click.option("--testing", is_flag=True, help="Set to use testing ports by default")
@click.option(
    "--profile",
    default=None,
    help="Named instance profile. --testing is an alias for --profile testing.",
)
@click.option(
    "--request-timeout",
    default=None,
    type=float,
    callback=_validate_request_timeout,
    help="Give up when the server sends nothing for this many seconds. No limit by default.",
)
@click.pass_context
def main(
    ctx,
    testing: bool,
    verbose: bool,
    host: Optional[str],
    port: Optional[int],
    profile: Optional[str],
    request_timeout: Optional[float],
):
    ctx.obj = _Context()
    # default=None so `--port 5600` is a real override, not discarded as
    # "the Click default". None lets ActivityWatchClient read the profile
    # config (5600 / 5666 / baked research port).
    ctx.obj.client = aw_client.ActivityWatchClient(
        host=host,
        port=port,
        testing=testing,
        profile=profile,
        request_timeout=request_timeout,
    )
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO)


@main.command(help="Send a heartbeat to bucket with ID `bucket_id` with JSON `data`")
@click.argument("bucket_id")
@click.argument("data")
@click.option("--pulsetime", default=60, help="pulsetime to use for merging heartbeats")
@click.pass_obj
def heartbeat(obj: _Context, bucket_id: str, data: str, pulsetime: int):
    now = datetime.now(timezone.utc)
    e = Event(duration=0, data=json.loads(data), timestamp=now)
    print(e)
    obj.client.heartbeat(bucket_id, e, pulsetime)


@main.command(help="List all buckets")
@click.pass_obj
def buckets(obj: _Context):
    buckets = obj.client.get_buckets()
    print("Buckets:")
    for bucket in buckets:
        print(f" - {bucket}")


@main.command(help="Query events from bucket with ID `bucket_id`")
@click.argument("bucket_id")
@click.pass_obj
def events(obj: _Context, bucket_id: str):
    events = obj.client.get_events(bucket_id)
    print("events:")
    for e in events:
        print(
            " - {} ({}) {}".format(
                e.timestamp.replace(tzinfo=None, microsecond=0),
                str(e.duration).split(".")[0],
                e.data,
            )
        )


@main.command(help="Run a query in file at `path` on the server")
@click.argument("path")
@click.option("--name")
@click.option("--cache", is_flag=True)
@click.option("--json", "_json", is_flag=True)
@click.option("--start", default=now - td1day, type=click.DateTime())
@click.option("--stop", default=now + td1yr, type=click.DateTime())
@click.option(
    "--timezone",
    help="Time zone for start and stop options."
    " Must be a valid IANA identifier like e.g. 'Europe/Warsaw'."
    " Defaults to the system time zone.",
)
@click.pass_obj
def query(
    obj: _Context,
    path: str,
    cache: bool,
    _json: bool,
    start: datetime,
    stop: datetime,
    timezone: str,
    name: Optional[str] = None,
):
    with open(path) as f:
        query = f.read()

    if timezone:
        zone_info = ZoneInfo(timezone)
        if start.tzinfo is None:
            start = start.replace(tzinfo=zone_info)
        if stop.tzinfo is None:
            stop = stop.replace(tzinfo=zone_info)
    if not start.tzinfo:
        start = start.astimezone()
    if not stop.tzinfo:
        stop = stop.astimezone()

    result = obj.client.query(query, [(start, stop)], cache=cache or None, name=name)
    if _json:
        print(json.dumps(result))
    else:
        for period in result:
            # AQL can return any JSON value, not only lists of events.
            if not (
                isinstance(period, list)
                and all(
                    isinstance(event, dict)
                    and type(event.get("duration")) in (int, float)
                    and isinstance(event.get("data"), dict)
                    for event in period
                )
            ):
                print(json.dumps(period))
                continue

            print(f"Showing 10 out of {len(period)} events:")
            for event in period[:10]:
                print(
                    " - Duration: {} \tData: {}".format(
                        str(timedelta(seconds=event["duration"])).split(".")[0],
                        event["data"],
                    )
                )
            print(
                "Total duration:\t",
                timedelta(seconds=sum(e["duration"] for e in period)),
            )


def _audible_browser_buckets(
    client: aw_client.ActivityWatchClient, hostname: str
) -> List[str]:
    """Browser buckets whose sound counts as activity, as on the Activity page.

    Older browser extensions didn't know the computer's name. Their buckets are
    used only when this is the one computer on the server and has no other
    browser bucket; else the sound could come from another computer.
    """
    buckets = client.get_buckets()
    computers = {_bucket_hostname(bid, bucket) for bid, bucket in buckets.items()}
    computers.discard(None)
    return find_browser_buckets(buckets, hostname) or find_browser_buckets(
        buckets, hostname, include_legacy=computers == {hostname}
    )


def _always_active_pattern(client: aw_client.ActivityWatchClient) -> Optional[str]:
    """Apps and titles that always count as activity, from the web UI's settings."""
    try:
        pattern = client.get_setting("always_active_pattern")
    except Exception:
        logger.warning("Failed to get the always active pattern, continuing without it")
        return None
    if pattern is None or isinstance(pattern, str):
        return pattern
    # Older versions of the web UI stored a pattern like `2048` as a number.
    return json.dumps(pattern)


@main.command(help="Generate an activity report")
@click.argument("hostname")
@click.option("--name", help="Query name (required with --cache)")
@click.option("--cache", is_flag=True)
@click.option("--start", default=now - td1day, type=click.DateTime())
@click.option("--stop", default=now + td1yr, type=click.DateTime())
@click.option("--limit", default=10)
@click.pass_obj
def report(
    obj: _Context,
    hostname: str,
    cache: bool,
    start: datetime,
    stop: datetime,
    name: Optional[str] = None,
    limit: int = 10,
):
    logger.info(f"Querying between {start} and {stop}")
    bid_window = f"aw-watcher-window_{hostname}"
    bid_afk = f"aw-watcher-afk_{hostname}"

    if not start.tzinfo:
        start = start.astimezone()
    if not stop.tzinfo:
        stop = stop.astimezone()

    classes = get_classes(obj.client)
    params = queries.DesktopQueryParams(
        bid_browsers=_audible_browser_buckets(obj.client, hostname),
        classes=classes,
        filter_classes=[],
        filter_afk=True,
        include_audible=True,
        always_active_pattern=_always_active_pattern(obj.client),
        bid_window=bid_window,
        bid_afk=bid_afk,
    )
    query = queries.fullDesktopQuery(params)
    logger.debug("Query: \n" + queries.pretty_query(query))

    result = obj.client.query(query, [(start, stop)], cache=cache or None, name=name)

    # TODO: Print titles, apps, categories, with most time
    for period in result:
        print()
        # print(period["window"]["cat_events"])

        cat_events = _parse_events(period["window"]["cat_events"])
        print_top(
            cat_events,
            lambda e: " > ".join(e.data["$category"]),
            title="Categories",
            n=limit,
        )

        title_events = _parse_events(period["window"]["title_events"])
        print_top(title_events, lambda e: e.data["title"], title="Titles", n=limit)

        print(
            "Total duration:\t",
            timedelta(seconds=period["window"]["duration"]),
        )


def _parse_events(events: List[dict]) -> List[Event]:
    return [Event(**event) for event in events]


def print_top(events: List[Event], key=lambda e: e.data, title="Events", n=10):
    print(f"Top {n} {title}" + (f" (out of {len(events)})" if len(events) > n else ""))
    print(
        tabulate(
            [
                (event.duration, key(event))
                for event in sorted(events, key=lambda e: e.duration, reverse=True)[:n]
            ],
            headers=["Duration", "Key"],
        )
    )
    print()


@main.command(help="Query 'canonical events' for a single host (filtered, classified)")
@click.argument("hostname")
@click.option("--name", help="Query name (required with --cache)")
@click.option("--cache", is_flag=True)
@click.option("--start", default=now - td1day, type=click.DateTime())
@click.option("--stop", default=now + td1yr, type=click.DateTime())
@click.option(
    "--format",
    type=click.Choice(["table", "json"]),
    default="table",
    help="Output format (table or json)",
)
@click.pass_obj
def canonical(
    obj: _Context,
    hostname: str,
    cache: bool,
    start: datetime,
    stop: datetime,
    format: str,
    name: Optional[str] = None,
):
    logger.info(f"Querying between {start} and {stop}")
    bid_window = f"aw-watcher-window_{hostname}"
    bid_afk = f"aw-watcher-afk_{hostname}"

    if not start.tzinfo:
        start = start.astimezone()
    if not stop.tzinfo:
        stop = stop.astimezone()

    classes = get_classes(obj.client)

    query = queries.canonicalEvents(
        queries.DesktopQueryParams(
            bid_window=bid_window,
            bid_afk=bid_afk,
            always_active_pattern=_always_active_pattern(obj.client),
            # Unlike fullDesktopQuery, canonicalEvents doesn't escape IDs itself.
            bid_browsers=[
                queries.escape_doublequote(bucket)
                for bucket in _audible_browser_buckets(obj.client, hostname)
            ],
            classes=classes,
        )
    )
    query = f"""{query}\n RETURN = events;"""
    logger.debug("Query: \n" + queries.pretty_query(query))

    result = obj.client.query(query, [(start, stop)], cache=cache or None, name=name)

    # TODO: Print titles, apps, categories, with most time
    for period in result:
        events = _parse_events(period)

        if format == "json":
            # Output as JSON array with ISO-8601 timestamps
            json_events = [
                {
                    "timestamp": e.timestamp.isoformat(),
                    "duration": e.duration.total_seconds(),
                    "data": e.data,
                }
                for e in events
            ]
            print(json.dumps(json_events))
        else:
            # Table format (original behavior)
            print()
            print(f"Showing last 10 out of {len(events)} events:")

            print(
                tabulate(
                    [
                        (
                            str(e.timestamp).split(".")[0],
                            str(e.duration).split(".")[0],
                            f"[{e.data['app']}] {textwrap.shorten(e.data['title'], 60, placeholder='...')}",
                        )
                        for e in events[-10:]
                    ],
                    headers=["Timestamp", "Duration", "Data"],
                )
            )

            print()
            print(
                "Total duration:\t",
                timedelta(seconds=sum(e["duration"] for e in period)),
            )


@main.command(
    help="Generate a bounded, privacy-safe activity summary without raw titles or URLs"
)
@click.argument("hostname")
@click.option("--start", default=now - td1day, type=click.DateTime())
@click.option("--stop", default=now, type=click.DateTime())
@click.option("--limit", default=20, type=click.IntRange(min=1))
@click.option(
    "--format",
    "output_format",
    default="table",
    type=click.Choice(["table", "json"]),
    show_default=True,
)
@click.option(
    "--include-apps/--no-apps",
    default=True,
    help="Include application-name totals",
)
@click.option(
    "--include-domains/--no-domains",
    default=True,
    help="Include domain-only browser totals; full URLs are always omitted",
)
@click.option(
    "--include-legacy-buckets",
    is_flag=True,
    default=False,
    help=(
        "Include browser buckets that report no hostname. Only safe on a "
        "single-machine server; on a shared server they may belong to another host"
    ),
)
@click.option(
    "--timezone",
    help="Time zone for start and stop options (for example, 'America/Chicago')",
)
@click.pass_obj
def summary(
    obj: _Context,
    hostname: str,
    start: datetime,
    stop: datetime,
    limit: int,
    output_format: str,
    include_apps: bool,
    include_domains: bool,
    include_legacy_buckets: bool,
    timezone: Optional[str],
):
    if timezone:
        zone_info = ZoneInfo(timezone)
        start = start.replace(tzinfo=zone_info)
        stop = stop.replace(tzinfo=zone_info)

    if not start.tzinfo:
        start = start.astimezone()
    if not stop.tzinfo:
        stop = stop.astimezone()
    if stop <= start:
        raise click.ClickException("--stop must be later than --start")

    buckets = obj.client.get_buckets()
    for watcher in ("aw-watcher-window", "aw-watcher-afk"):
        if not any(bid.startswith(f"{watcher}_{hostname}") for bid in buckets):
            known = sorted(
                bid.split("_", 1)[1] for bid in buckets if bid.startswith(f"{watcher}_")
            )
            raise click.ClickException(
                f"No data from {watcher} for '{hostname}'. "
                f"Computers with data: {', '.join(known) or 'none'}"
            )
    # Also with --no-domains: a tab that plays sound counts as active, so the
    # totals would change without the browser.
    browser_buckets = find_browser_buckets(
        buckets, hostname, include_legacy=include_legacy_buckets
    )
    params = queries.DesktopQueryParams(
        bid_window=f"aw-watcher-window_{hostname}",
        bid_afk=f"aw-watcher-afk_{hostname}",
        bid_browsers=browser_buckets,
        always_active_pattern=_always_active_pattern(obj.client),
        classes=get_classes(obj.client),
    )
    query = queries.privacySummary(params, limit=limit)
    logger.debug("Query: \n" + queries.pretty_query(query))
    result = obj.client.query(query, [(start, stop)])
    if not result:
        raise click.ClickException("ActivityWatch returned no summary data")

    payload = build_summary(
        result[0],
        start,
        stop,
        include_apps=include_apps,
        include_domains=include_domains,
        limit=limit,
        include_legacy_buckets=include_legacy_buckets,
    )
    if output_format == "json":
        print(json.dumps(payload, indent=2))
    else:
        print(format_summary(payload))


if __name__ == "__main__":
    main()
