"""
Sends the hours you spent on a category or a website to a goal on beeminder.com, one number per day.

Only the day and the hours are sent, no titles, apps or addresses.

Set these environment variables:

  BEEMINDER_USERNAME  YOU in the address of your goal, beeminder.com/YOU/GOAL
  BEEMINDER_TOKEN     log in and open https://www.beeminder.com/api/v1/auth_token.json to see it.
                      Keep it secret, whoever has it can change your goals.

This script needs a newer aw-client than 0.5.15:

  $ pip install "aw-client @ https://github.com/ActivityWatch/aw-client/archive/master.zip"

With a goal beeminder.com/YOU/coding that counts hours and starts on 15 January:

  $ python3 send_to_beeminder.py coding --since 2027-01-15 --category "Work > Programming"

Or the time on a website (needs the ActivityWatch extension in your browser):

  $ python3 send_to_beeminder.py course --since 2027-01-15 --site coursera.org

Add --dry-run to see the numbers without sending them.

Run it as often as you like, for example every 30 minutes from cron, a systemd timer or the Windows
Task Scheduler. It sends the last seven days each time and replaces the numbers it sent before, so
a category you change later is corrected there too. (A number you edit on Beeminder is overwritten.)

Use one command per goal and computer: a second one with another category or website replaces the
numbers of the first. Two computers can send to the same goal, if it adds up the numbers of a day.
After you change your token, set --since to that day: numbers sent with the old one are not replaced.

Your day begins when it does in ActivityWatch (Settings > Start of day, normally 04:00). Set the
deadline of the goal to an hour later, so that the last numbers of a day arrive before Beeminder
closes it, and run the script once more before you switch the computer off.

A day on which ActivityWatch recorded nothing is left out, not sent as 0. If your goal is to do less
of something and the computer was off, enter that 0 on Beeminder yourself.
"""

import argparse
import hashlib
import json
import os
import re
import socket
import sys
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests
from aw_client import ActivityWatchClient
from aw_client.queries import DesktopQueryParams, canonicalEvents
from aw_client.summary import find_browser_buckets

URL = "https://www.beeminder.com/api/v1/users/{}/goals/{}/datapoints.json"
DAYS = 7


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Not sent: the environment variable {name} is not set")
    return value


def day_periods(
    now: datetime, since: date, start_of_day: time
) -> Dict[date, Tuple[datetime, datetime]]:
    """The last days up to today, each from one start of day to the next, in local time."""

    def start(day: date) -> datetime:
        return datetime.combine(day, start_of_day).astimezone()

    today = now.date() if now >= start(now.date()) else now.date() - timedelta(days=1)
    days = [today - timedelta(days=i) for i in reversed(range(DAYS))]
    return {d: (start(d), start(d + timedelta(days=1))) for d in days if d >= since}


def seconds_in_category(result: dict, category: List[str]) -> float:
    """Includes the categories below it, as the Activity page does."""
    return sum(
        e["duration"]
        for e in result["category_events"]
        if e["data"]["$category"][: len(category)] == category
    )


def seconds_on_site(result: dict, site: str) -> float:
    """Includes its subdomains."""
    return sum(
        e["duration"]
        for e in result["domain_events"]
        if f".{e['data'].get('$domain', '')}".endswith(f".{site}")
    )


def hours_per_day(
    aw: ActivityWatchClient, args: argparse.Namespace
) -> Dict[date, Optional[float]]:
    """None for a day on which nothing was recorded."""
    buckets = aw.get_buckets()
    window, afk = (f"aw-watcher-{w}_{args.hostname}" for w in ("window", "afk"))
    computers = sorted(
        b.split("_", 1)[1] for b in buckets if b.startswith("aw-watcher-window_")
    )
    if window not in buckets or afk not in buckets:
        sys.exit(
            f"Not sent: no data from a computer named {args.hostname!r}. "
            f"Choose one with --hostname: {', '.join(computers) or 'there is none'}"
        )
    # Older browser extensions didn't know the computer's name. With a second
    # computer on this server, their data could be from there.
    browsers = find_browser_buckets(
        buckets, args.hostname, include_legacy=computers == [args.hostname]
    )
    if args.site and not browsers:
        sys.exit(
            "Not sent: found no data from the ActivityWatch browser extension "
            f"that belongs to {args.hostname!r}"
        )

    classes: List[Tuple[List[str], dict]] = []
    if args.category:
        # Not aw_client.classes.get_classes: it falls back to its own default
        # categories, which give other hours than those of the web UI.
        saved = aw.get_setting("classes")
        if isinstance(saved, str):
            saved = json.loads(saved)
        if saved is None:
            sys.exit(
                "Not sent: your categories are not saved yet. In ActivityWatch, open Settings > "
                "Categorization, click 'Restore defaults' or edit them, and then 'Save'"
            )
        classes = [(c["name"], c["rule"]) for c in saved]
        names = [name for name, _ in classes] + [["Uncategorized"]]
        if not any(name[: len(args.category)] == args.category for name in names):
            known = "\n  ".join(" > ".join(name) for name in names)
            sys.exit(
                f"Not sent: no category {' > '.join(args.category)!r}. There are:\n  {known}"
            )

    start_of_day = time.fromisoformat(str(aw.get_setting("startOfDay") or "04:00"))
    periods = day_periods(datetime.now().astimezone(), args.since, start_of_day)
    if not periods:
        sys.exit(f"Not sent: {args.since} is still to come")

    always_active = aw.get_setting("always_active_pattern")
    params = DesktopQueryParams(
        bid_window=window,
        bid_afk=afk,
        bid_browsers=browsers,
        classes=classes,
        always_active_pattern=str(always_active) if always_active else None,
    )
    # Exact bucket IDs: a server could otherwise take "pc2" when asked for "pc"
    query = f"""
    {canonicalEvents(params, exact_bucket_ids=True)}
    category_events = merge_events_by_keys(events, ["$category"]);
    domain_events = [];
    """
    if browsers:
        query += """
        browser_events = filter_period_intersect(browser_events, not_afk);
        domain_events = merge_events_by_keys(browser_events, ["$domain"]);
        """
    query += """
    RETURN = {"category_events": category_events, "domain_events": domain_events};
    """
    hours: Dict[date, Optional[float]] = {}
    for day, result in zip(periods, aw.query(query, list(periods.values()))):
        start, end = periods[day]
        if not all(aw.get_events(b, 1, start, end) for b in (window, afk)):
            hours[day] = None
            continue
        seconds = (
            seconds_in_category(result, args.category)
            if args.category
            else seconds_on_site(result, args.site)
        )
        hours[day] = round(seconds / 3600, 2)
    if args.site and not any(hours.values()):
        print(f"No time on {args.site} on any of these days. Is it spelled right?")
    return hours


def send(
    username: str, token: str, goal: str, hostname: str, day: date, hours: float
) -> None:
    # Beeminder replaces the number it already has under the same requestid. With
    # the computer in it, two computers can add to one goal. Hashed together with
    # the token, because other people may be able to see the goal, and could find
    # the name from a hash of the name alone by trying likely ones.
    computer = hashlib.sha256(f"{token}:{hostname}".encode()).hexdigest()[:8]
    response = requests.post(
        URL.format(username, goal),
        data={
            "auth_token": token,
            "value": hours,
            "daystamp": day.strftime("%Y%m%d"),
            "comment": "ActivityWatch",
            "requestid": f"activitywatch-{computer}-{day}",
        },
        timeout=60,
    )
    # "duplicate datapoint" is the answer when the number has not changed
    if not response.ok and "duplicate" not in response.text.lower():
        hint = {
            401: "check BEEMINDER_TOKEN",
            404: "check BEEMINDER_USERNAME and the name of the goal",
        }.get(response.status_code, response.text[:200])
        sys.exit(f"Not sent: Beeminder answered {response.status_code}, {hint}")


def site_name(text: str) -> str:
    """Also takes an address copied from the browser."""
    text = text.strip().lower()
    host = urlsplit(text if re.match(r"\w+://", text) else f"//{text}").hostname
    name = re.sub(r"^www\.", "", host or "")
    if not name:
        raise argparse.ArgumentTypeError("the website is empty")
    return name


def category_name(text: str) -> List[str]:
    name = [part.strip() for part in text.split(">")]
    if not all(name):
        raise argparse.ArgumentTypeError("the category is empty")
    return name


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sends the hours you spent on a category or a website to a goal on beeminder.com"
    )
    parser.add_argument(
        "goal", help="the last part of its address, beeminder.com/YOU/GOAL"
    )
    parser.add_argument(
        "--since",
        required=True,
        type=date.fromisoformat,
        metavar="YYYY-MM-DD",
        help="the day the goal starts; earlier days are never sent",
    )
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument(
        "--category",
        type=category_name,
        help='for example "Work" or "Work > Programming"',
    )
    what.add_argument(
        "--site",
        type=site_name,
        help="for example coursera.org",
    )
    parser.add_argument("--hostname", default=socket.gethostname())
    parser.add_argument("--dry-run", action="store_true", help="only show the numbers")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    username = "" if args.dry_run else require_env("BEEMINDER_USERNAME")
    token = "" if args.dry_run else require_env("BEEMINDER_TOKEN")
    try:
        hours = hours_per_day(ActivityWatchClient("send-to-beeminder"), args)
        for day, value in hours.items():
            if value is None:
                print(f"{day}  left out, ActivityWatch recorded nothing")
                continue
            if not args.dry_run:
                send(username, token, args.goal, args.hostname, day, value)
            print(f"{day}  {value:.2f} hours{' (not sent)' if args.dry_run else ''}")
    except requests.ConnectionError as e:
        host = e.request.url.split("/")[2] if e.request and e.request.url else "server"
        sys.exit(f"Not sent: no connection to {host}")
    except requests.RequestException as e:
        sys.exit(f"Not sent: {e}")


if __name__ == "__main__":
    main()
