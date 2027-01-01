#!/usr/bin/env python3

import json
import logging
import math
import textwrap

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import click
import requests
from aw_core import Event
from tabulate import tabulate

import aw_client

from . import queries
from .classes import get_classes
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


def _validate_timezone(
    ctx: click.Context, param: click.Parameter, value: Optional[str]
) -> Optional[str]:
    if value:
        try:
            ZoneInfo(value)
        # Not only ZoneInfoNotFoundError (a KeyError): "../x" is a ValueError, and
        # "Europe" is a folder of the time zone database, so an OSError.
        except (KeyError, ValueError, OSError):
            raise click.BadParameter(
                f"unknown time zone '{value}', expected a name like 'Europe/Warsaw'"
            ) from None
    return value


def _check_cache_name(cache: bool, name: Optional[str]) -> None:
    if cache and not name:
        raise click.UsageError("--cache needs a name for the query: add --name NAME")


def _server_reason(response: requests.Response) -> str:
    """What the server says went wrong, or only the status if it says nothing."""
    status = f"HTTP {response.status_code}"
    try:
        reason = response.json()["message"]
    except (ValueError, KeyError, TypeError):
        return status
    return f"{reason} ({status})"


class _Group(click.Group):
    """Commands that end with one line, not a traceback, when a request fails."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except requests.RequestException as e:
            logger.debug("Request failed", exc_info=True)
            raise click.ClickException(self._explain(ctx, e)) from e

    @staticmethod
    def _explain(ctx: click.Context, e: requests.RequestException) -> str:
        address = ctx.obj.client.server_address
        if e.response is not None:
            return f"ActivityWatch refused the request: {_server_reason(e.response)}"
        if isinstance(e, requests.Timeout):
            return f"ActivityWatch at {address} did not answer in time"
        if isinstance(e, requests.ConnectionError) and not isinstance(
            e, (requests.exceptions.SSLError, requests.exceptions.ProxyError)
        ):
            return f"Can't reach ActivityWatch at {address}. Is it running?"
        return f"The request to ActivityWatch at {address} failed: {e}"


def _check_host(buckets: Dict[str, dict], hostname: str) -> None:
    """Say which computers there are, if there is no data from *hostname*."""
    for watcher in ("aw-watcher-window", "aw-watcher-afk"):
        if not any(bid.startswith(f"{watcher}_{hostname}") for bid in buckets):
            known = sorted(
                bid.split("_", 1)[1] for bid in buckets if bid.startswith(f"{watcher}_")
            )
            raise click.ClickException(
                f"No data from {watcher} for '{hostname}'. "
                f"Computers with data: {', '.join(known) or 'none'}"
            )


def _query_host(
    client: aw_client.ActivityWatchClient, hostname: str, query: str, *args, **kwargs
) -> List[Any]:
    """Run a query about *hostname*; if it is refused, check the name first."""
    try:
        return client.query(query, *args, **kwargs)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 400:
            try:
                buckets = client.get_buckets()
            except requests.RequestException:
                raise e from None  # the refusal says more than this failure
            _check_host(buckets, hostname)
        raise


@click.group(
    cls=_Group,
    help="CLI utility for aw-client to aid in interacting with the ActivityWatch server",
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
    try:
        parsed = json.loads(data)
    except ValueError as err:
        raise click.BadParameter(f"not valid JSON: {err}", param_hint="DATA") from err
    if not isinstance(parsed, dict):
        raise click.BadParameter(
            """must be a JSON object, like '{"title": "x"}'""", param_hint="DATA"
        )
    e = Event(duration=0, data=parsed, timestamp=now)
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
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option("--name")
@click.option("--cache", is_flag=True)
@click.option("--json", "_json", is_flag=True)
@click.option("--start", default=now - td1day, type=click.DateTime())
@click.option("--stop", default=now + td1yr, type=click.DateTime())
@click.option(
    "--timezone",
    callback=_validate_timezone,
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
    _check_cache_name(cache, name)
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
    _check_cache_name(cache, name)
    logger.info(f"Querying between {start} and {stop}")
    bid_window = f"aw-watcher-window_{hostname}"
    bid_afk = f"aw-watcher-afk_{hostname}"

    if not start.tzinfo:
        start = start.astimezone()
    if not stop.tzinfo:
        stop = stop.astimezone()

    bid_browsers: List[str] = []

    classes = get_classes(obj.client)
    params = queries.DesktopQueryParams(
        bid_browsers=bid_browsers,
        classes=classes,
        filter_classes=[],
        filter_afk=True,
        include_audible=True,
        bid_window=bid_window,
        bid_afk=bid_afk,
    )
    query = queries.fullDesktopQuery(params)
    logger.debug("Query: \n" + queries.pretty_query(query))

    result = _query_host(
        obj.client, hostname, query, [(start, stop)], cache=cache or None, name=name
    )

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
    _check_cache_name(cache, name)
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
            classes=classes,
        )
    )
    query = f"""{query}\n RETURN = events;"""
    logger.debug("Query: \n" + queries.pretty_query(query))

    result = _query_host(
        obj.client, hostname, query, [(start, stop)], cache=cache or None, name=name
    )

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
    callback=_validate_timezone,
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
    _check_host(buckets, hostname)
    # Also with --no-domains: a tab that plays sound counts as active, so the
    # totals would change without the browser.
    browser_buckets = find_browser_buckets(
        buckets, hostname, include_legacy=include_legacy_buckets
    )
    params = queries.DesktopQueryParams(
        bid_window=f"aw-watcher-window_{hostname}",
        bid_afk=f"aw-watcher-afk_{hostname}",
        bid_browsers=browser_buckets,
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
