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
```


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

## Desktop-query browser buckets

`fullDesktopQuery` recognizes dedicated `aw-watcher-web-chromium`, `-arc`,
`-dia` and `-helium` watcher IDs as well as the existing browser types, with
normal hostname or `-synced-from-<host>` suffixes. Matching is exact on the
watcher part, so a browser name in the hostname does not select that browser.

Chromium, Arc, Dia, Helium and Brave can also use the generic Chrome extension
bucket. For each fork, a dedicated bucket explicitly supplied in `bid_browsers`
takes precedence over the Chrome bucket, regardless of list order. This is
bucket-presence precedence, not gap filling: if the dedicated bucket has no
events for an interval, the generic bucket is not used for that fork during
that interval. As before, the first supplied bucket for each browser is used;
callers must select the appropriate host's buckets.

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

All HTTP verbs use a finite **10-second connect/read inactivity timeout** by
default. Set `ActivityWatchClient(..., request_timeout=30)` to change the
client-wide policy, including queued heartbeats and bucket registration.
The CLI exposes the same policy as `aw-client --request-timeout 120 query ...`.
This replaces previously unbounded HTTP waits; callers of large event reads,
bulk inserts, or CLI reports may need a larger policy on slow servers.
Values must be positive and finite. A timeout raises `requests.Timeout`;
queued heartbeat timeouts retain the pending SQLite request for replay.

`get_info`, `query`, `import_bucket`, `export_bucket` and `export_all` accept a
keyword-only `timeout=` override, for example `client.export_all(timeout=120)`.
`None` means use the client's policy, **not** disable timeouts. A long operation's
override does not change the queue's policy. Operations without an override
(`get_events`, `get_eventcount`, `insert_events`, `delete_events`, `get_setting`,
`set_setting`, non-queued `heartbeat`) use the client-wide policy, so raise it
when they legitimately take longer than 10 seconds.

`wait_for_start(timeout=10)` retries connection errors and timeouts until its
startup budget expires. Each attempt uses at most half the remaining budget
because Requests applies its timeout separately to connect and read, but never
less than a 0.1-second floor (or the client-wide policy if smaller). Once the
budget is spent it makes at most one final probe with that floor, so a server
that came up during the last backoff interval is still detected. That final probe means the call can overrun
its budget by up to one floor timeout for connect plus one for read (about 0.2
seconds with the default floor), plus scheduling overhead.

`disconnect()` stops and joins the worker; it does not drain the queue. Against
an accepted-but-silent loopback peer, the in-flight request is limited by the
configured read timeout, and registration stops between buckets. Remaining
requests stay on disk for reconnect. A stop requested during thread startup is
also preserved. With the default policy, a silent connected peer therefore
normally adds at most 10 seconds to shutdown (up to another connect timeout if
connection establishment is still in progress), plus scheduling overhead.

These are socket inactivity limits, **not strict whole-operation deadlines**.
DNS resolution, multiple connection addresses, redirects, or a response that
keeps trickling bytes can exceed them; the joining shutdown does not impose a
separate wall-clock cutoff for those cases.

## Debugging

* Run python with `LOG_LEVEL=debug` to get additional debugging output
* If invalid events have been queued for submission, you may need to delete the file-based queues generated by this library
* To use the development version of this library use `aw-client = {path = "../aw-client" }` in `pyproject.toml`

## Examples

The [`examples/`](examples/) directory contains a couple of example scripts, including:

 - [`time_spent_today.py`](examples/time_spent_today.py) - fetches all non-afk events and sums their duration to get the total active time for the day.
 - [`working_hours.py`](https://github.com/ActivityWatch/aw-client/blob/master/examples/working_hours.py) - computes hours worked per day (matching a "work" category rule), and exports matching events to a JSON file (for auditing).
 - [`load_dataframe.py`](https://github.com/ActivityWatch/aw-client/blob/master/examples/load_dataframe.py) - loads events from a host using a categorizing & AFK-filtering query, put result in a pandas dataframe, and export as CSV.
 - [`merge_buckets.py`](examples/merge_buckets.py) - merges two buckets with non-intersecting events by moving all events from one into the other.
 - [`redact_sensitive.py`](examples/redact_sensitive.py) - redact sensitive events.

`load_dataframe.py` also handles empty query results, exporting a header-only CSV when requested.
