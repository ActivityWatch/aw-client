aw-client
=========

[![GitHub Actions badge](https://github.com/ActivityWatch/aw-client/workflows/Build/badge.svg)](https://github.com/ActivityWatch/aw-client/actions)
[![PyPI](https://img.shields.io/pypi/v/aw-client)](https://pypi.org/project/aw-client/)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)
[![Typechecking: Mypy](http://www.mypy-lang.org/static/mypy_badge.svg)](http://mypy-lang.org/)

Client library for ActivityWatch in Python.

Please see [the documentation][docs] for usage, and take a look at `examples/`.

 - [Documentation][docs]
 - [API Reference][apiref]

[docs]: https://docs.activitywatch.net/en/latest/
[apiref]: https://docs.activitywatch.net/en/latest/api/python.html#aw-client

## How to install

Install from pip: `pip install aw-client`

Install the latest version directly from github without cloning: `pip install git+https://github.com/ActivityWatch/aw-client.git`

To install from a cloned version:

 - clone repo: `git clone https://github.com/ActivityWatch/aw-client.git`
 - cd into the directory: `cd aw-client`
 - run `poetry install` (will create a virtualenv, if none activated)
   - If you don't want to use poetry you can also use `pip install .`, but that might not get the exact version of the dependencies (due to not reading the `poetry.lock` file).

## Usage

### Graceful shutdown of queued heartbeats

Stop heartbeat-producing threads before calling `disconnect()`.
`disconnect()` (also called when leaving `with client:`) persists the final
premerged heartbeat interval before stopping the queue worker. It preserves
only activity already observed; it does not extend an interval to shutdown
time or wait for the server to receive the queue. Abrupt termination such as
SIGKILL or power loss can still lose heartbeat state held only in memory.

If storage rejects a pending heartbeat, `disconnect()` stops the worker and
logs an error without raising. Unwritten intervals remain in that client object
for retry: recover storage and call `disconnect()` again before exiting.
Successfully queued intervals are not queued a second time.

For the CLI:

```
$ aw-client --help
Usage: aw-client [OPTIONS] COMMAND [ARGS]...

  CLI utility for aw-client to aid in interacting with the ActivityWatch
  server

Options:
  --host TEXT     Address of host
  --port INTEGER  Port to use
  -v, --verbose   Verbosity
  --testing       Set to use testing ports by default
  --help          Show this message and exit.

Commands:
  buckets    List all buckets
  canonical  Query 'canonical events' for a single host (filtered,...
  events     Query events from bucket with ID `bucket_id`
  heartbeat  Send a heartbeat to bucket with ID `bucket_id` with JSON `data`
  query      Run a query in file at `path` on the server
  report     Generate an activity report
  summary    Generate a bounded, privacy-safe activity summary without raw titles or URLs
```

### Privacy-safe summaries

The `summary` command aggregates data on the local ActivityWatch server and emits
category, application, and optional domain totals. It never includes raw events,
window titles, full URLs, document names, or message subjects in its output.

```bash
aw-client summary HOSTNAME --start 2026-08-17 --stop 2026-08-18
aw-client summary HOSTNAME --start 2026-08-17 --stop 2026-08-18 --format json
aw-client summary HOSTNAME --start 2026-08-17 --stop 2026-08-18 --format json --no-domains
aw-client summary HOSTNAME --start 2026-08-17 --stop 2026-08-18 --format json --no-apps --no-domains
```

Browser buckets are scoped to `HOSTNAME`. Buckets that report no hostname (or
`unknown`) cannot be attributed to a machine, so they are excluded by default — on a
server collecting from several machines they may belong to a different host. A synced
bucket (its name ends in `-synced-from-HOST`) counts for the machine it comes from. If you
run a single-machine server and want those legacy buckets counted, opt in. They
count only for time in which `HOSTNAME`'s own bucket of that browser has nothing:

```bash
aw-client summary HOSTNAME --start 2026-08-17 --stop 2026-08-18 --include-legacy-buckets
```

The JSON format is intended for bounded, review-before-send assistant workflows.
Category names, application names, and domains can still be sensitive. Review the
exact payload before sharing it with any third-party service, and use `--no-domains`
or `--no-apps --no-domains` when those totals are unnecessary.


## Server URL configuration

To connect through an HTTPS reverse proxy, set `baseurl` in the `[server]`
section of your `aw-client` configuration file:

```toml
[server]
baseurl = "https://aw.example.com/activitywatch"
```

Use the URL prefix **before** `/api/0`; a path prefix and a trailing slash are
supported. Only HTTP(S) URLs without embedded credentials, a query or a fragment
are accepted. TLS certificate verification remains enabled.

`baseurl` takes precedence over configured `hostname`/`port` and the constructor's
`protocol`. An explicitly passed `host` or `port` (including CLI `--host`/`--port`)
opts out of `baseurl` and uses the existing protocol/host/port behavior. An absent
or empty `baseurl` preserves that behavior too. A profile is an isolated instance
with its own configuration directory, so set `baseurl` in the `[server]` section of
that profile's own `aw-client.toml` (for example
`~/.config/activitywatch-research/aw-client/aw-client.toml`). No
`[server-<profile>]` section is needed, with one exception.

The `testing` profile: the built-in configuration already defines
`[server-testing]`, and that section wins over `[server]`. So with
`--testing` (an alias for `--profile testing`), set `baseurl` in
`[server-testing]` of the testing profile's own `aw-client.toml`:

```toml
[server-testing]
baseurl = "https://aw-testing.example.com/activitywatch"
```

Local API-key discovery and proxy bypass use the configured URL's actual host
and port, not the default loopback address. Remote URLs do not receive a key
read from the local server configuration.

## Query categories: migration note

`QueryParams`, `DesktopQueryParams` and `AndroidQueryParams` now default
`classes` to `None`, meaning "fetch categories from server settings". Previously,
`classes=[]` was also a fetch sentinel; it now explicitly means "no categories",
so events receive `["Uncategorized"]`. This also applies when forwarding
`classes` through `multideviceHostParams` and building multidevice queries.

If your caller passes `classes=[]` to request server-side categories, omit the
argument or pass `classes=None` instead. Code that reads `params.classes` before
query construction must handle `None` rather than assuming it is iterable.
Category filters still apply: `filter_classes=[["Work"]]` with `classes=[]`
returns no events, while `filter_classes=[["Uncategorized"]]` selects them.

`get_classes()` also preserves a stored empty list (including the JSON string
`"[]"`) instead of substituting default rules. Missing, malformed or unavailable
settings still fall back to defaults.

## Server behind a login

If the server sits behind a reverse proxy that asks for a username and password
(for example nginx `auth_basic`), set them in the same `[server]` section:

```toml
[server]
baseurl = "https://aw.example.com/activitywatch"
auth_user = "alice"
auth_password = "secret"
```

Every request then carries `Authorization: Basic ...`, so every watcher and
script built on aw-client can reach the server. Set both or neither; an empty
password is allowed. A login cannot be combined with the local server's API
key, since both use the `Authorization` header. The password is readable by
anyone who can read this file, and over plain `http` to another machine it
crosses the network unencrypted: use an `https` baseurl there.

## Desktop-query browser buckets

`fullDesktopQuery` recognizes a dedicated watcher ID for each browser in
`browser_appnames` (`aw_client/queries.py`), such as `aw-watcher-web-arc`, with
normal hostname or `-synced-from-<host>` suffixes. Matching is exact on the
watcher part, so a browser name in the hostname does not select that browser.

Chromium, Arc, Dia, Helium, Brave, Atlas, Comet, Roar and Thorium can also use
the generic Chrome extension bucket. For the first five, a dedicated bucket
explicitly supplied in `bid_browsers` takes precedence over the Chrome bucket,
regardless of list order. This is bucket-presence precedence, not gap filling:
if the dedicated bucket has no events for an interval, the generic bucket is
not used for that fork during that interval.

All supplied buckets of a browser are used, for example an old one and the
current one. Time that is in several of them counts once, and the first supplied
bucket wins. Callers must select the appropriate host's buckets.

A browser name that is not in `browser_appnames`, typed in by hand in the
extension's settings (`aw-watcher-web-waterfox`), counts for the apps that have
it as a word in their name. Where the Firefox or Chrome bucket has the same time,
the browser's own bucket wins. `aw-watcher-web-unknown` is never used.

Zen and Floorp can have a bucket of their own and older events in the Firefox
bucket. Both are used, and time that is in both counts once.

## Persistent heartbeat queues and server destinations

Pending heartbeats are isolated by client name, profile and effective server
URL (scheme, hostname, port and reverse-proxy path prefix). URL host casing,
implicit default ports and a trailing slash do not create a second queue.
Different hostnames are kept separate even when DNS resolves them to the same
machine; path case and escaping are preserved. Non-default destination names
use a SHA-256 digest, not a raw URL or credentials.

For compatibility, the default local destination (`http://127.0.0.1:5600`, port
`5666` for the testing profile, no path prefix) keeps using the pre-upgrade
queue directory. Before this change every destination shared that one queue, so
the first client started for any other destination (a `localhost` hostname, a
custom port, `baseurl` or named profile server) adopts the old backlog once, by
renaming the directory to its own queue; nothing is copied, so the backlog is
never replayed to two servers, and later starts reuse it. The old queue records
no destination, so adoption goes to whichever non-default server starts first,
which matches where a shared queue would have been drained before. Adoption and
the default client's ownership marker are serialized by a lock file, so a live
queue is never renamed out from under an open connection. If the rename fails
(for example a permissions error) a warning is logged and the backlog stays in
the old directory. An explicit `RequestQueue(..., persistqueue_path=...)`
remains caller-owned, including responsibility for destination isolation.

Do not run an old client release against the same queue directories while
retargeting servers: old versions do not enforce this destination boundary.
This change does not alter queue payloads, retry/drop policy or dispatch order.

## HTTP timeouts

A watcher doesn't wait for ever on a server that accepts a request and never
answers: queued heartbeats, bucket creation and `get_info` give up after 10 seconds
without a byte. The heartbeat stays in the queue on disk and is sent again later.

All other calls (queries, exports, reading and inserting events) have no limit
unless you set one:

* `ActivityWatchClient(..., request_timeout=30)` limits every request, including
  those of a watcher. On the command line: `aw-client --request-timeout 30 ...`.
* `query`, `import_bucket`, `export_bucket`, `export_all` and `get_info` take
  `timeout=` for one call.

A limit that is reached raises `requests.Timeout`. It counts the time without any
answer, separately for connecting and for reading, so a slow answer that keeps
coming is not cut off.

`wait_for_start(timeout=10)` can overrun by about 0.2 seconds, for one last try.
`disconnect()` waits for the request in progress and leaves the rest on disk.

## Debugging

* Run python with `LOG_LEVEL=debug` to get additional debugging output
* If invalid events have been queued for submission, you may need to delete the file-based queues generated by this library
* To use the development version of this library use `aw-client = {path = "../aw-client" }` in `pyproject.toml`

## Examples

The [`examples/`](examples/) directory contains a couple of example scripts, including:

 - [`time_spent_today.py`](examples/time_spent_today.py) - prints how long you have been active today, from the same sources as "Time active" on the Activity page.
 - [`working_hours.py`](https://github.com/ActivityWatch/aw-client/blob/master/examples/working_hours.py) - computes hours worked per day (matching a "work" category rule), and exports matching events to a JSON file (for auditing).
 - [`load_dataframe.py`](https://github.com/ActivityWatch/aw-client/blob/master/examples/load_dataframe.py) - loads events from a host using a categorizing & AFK-filtering query, put result in a pandas dataframe, and export as CSV.
 - [`merge_buckets.py`](examples/merge_buckets.py) - merges two buckets with non-intersecting events by moving all events from one into the other.
 - [`email_report.py`](examples/email_report.py) - emails you a daily or weekly report, made by `aw-client summary`.
 - [`redact_sensitive.py`](examples/redact_sensitive.py) - redact sensitive events.
 - [`export_for_workflow_mining.py`](examples/export_for_workflow_mining.py) - exports canonical, categorized events to a flat JSON file (timestamp/duration/data per event) for use with external process-mining or workflow-discovery tools.

`load_dataframe.py` also handles empty query results, exporting a header-only CSV when requested.
