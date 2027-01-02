"""Privacy-safe ActivityWatch summary helpers."""

from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List

from tabulate import tabulate

from .queries import _bucket_hostname

Summary = Dict[str, Any]


def find_browser_buckets(
    buckets: Dict[str, dict], hostname: str, include_legacy: bool = False
) -> List[str]:
    """Return browser bucket IDs for a host.

    Host attribution uses the same ladder as
    :func:`aw_client.queries._bucket_hostname`: the bucket's ``hostname`` field,
    then its ``data.hostname``, then the ``-synced-from-<host>`` suffix on the
    bucket ID. That last rung matters here — aw-sync names the originating host
    in the suffix, so a synced browser bucket belongs to the host it was synced
    *from* rather than the machine serving it, and it is counted in that host's
    summary even when its metadata carries no usable hostname.

    Buckets the ladder cannot attribute to any host (no ``-synced-from-`` suffix
    and a hostname that is missing, empty, or ``"unknown"``) cannot be assigned
    to a machine. On a server collecting from several machines they may belong to
    a different host, so folding them into this host's summary would leak another
    machine's browsing domains. They are excluded unless the caller opts in with
    ``include_legacy``, which is only safe on a single-machine server.

    The host's own buckets come first: where two buckets of a browser cover the
    same time, the query takes the first, so a legacy bucket only fills the gaps.
    """
    own, legacy = set(), set()
    for bucket_id, bucket in buckets.items():
        if bucket.get("type") != "web.tab.current":
            continue

        bid = bucket.get("id") or bucket_id
        bucket_hostname = _bucket_hostname(bid, bucket)
        if bucket_hostname == hostname:
            own.add(bid)
        elif include_legacy and bucket_hostname is None:
            legacy.add(bid)
    return sorted(own) + sorted(legacy)


def _seconds(value: Any) -> float:
    return round(float(value or 0), 3)


def _aggregate_rows(
    events: Iterable[dict], data_key: str, output_key: str
) -> List[dict]:
    rows = []
    for event in events:
        value = (event.get("data") or {}).get(data_key)
        if value in (None, "", []):
            continue
        if data_key == "$category" and not isinstance(value, list):
            value = [str(value)]
        rows.append({output_key: value, "seconds": _seconds(event.get("duration"))})
    return sorted(rows, key=lambda row: row["seconds"], reverse=True)


def build_summary(
    result: dict,
    start: datetime,
    stop: datetime,
    include_apps: bool = True,
    include_domains: bool = True,
    limit: int = 20,
    include_legacy_buckets: bool = False,
) -> Summary:
    """Normalize an aggregate query result into a provider-neutral payload."""
    categories = _aggregate_rows(result.get("category_events", []), "$category", "name")
    apps = (
        _aggregate_rows(result.get("app_events", []), "app", "app")
        if include_apps
        else []
    )
    domains = (
        _aggregate_rows(result.get("domain_events", []), "$domain", "domain")
        if include_domains
        else []
    )

    active_seconds = _seconds(result.get("active_seconds"))
    uncategorized_seconds = _seconds(result.get("uncategorized_seconds"))
    categorized_seconds = _seconds(max(0, active_seconds - uncategorized_seconds))
    categorized_ratio = (
        round(categorized_seconds / active_seconds, 4) if active_seconds else 0
    )

    return {
        "source": "activitywatch",
        "schema_version": 1,
        "range": {
            "start": start.isoformat(),
            "end": stop.isoformat(),
            "timezone": str(start.tzinfo),
        },
        "totals": {
            "active_seconds": active_seconds,
            "categorized_seconds": categorized_seconds,
            "uncategorized_seconds": uncategorized_seconds,
            "categorized_ratio": categorized_ratio,
        },
        "categories": categories,
        "apps": apps,
        "domains": domains,
        "truncation": {
            "per_section_limit": limit,
            "policy": "top_by_duration",
        },
        "redaction": {
            "category_names": "included",
            "application_names": "included" if include_apps else "omitted",
            "window_titles": "omitted",
            "full_urls": "omitted",
            "document_names": "omitted",
            "chat_or_email_subjects": "omitted",
            "domains": "included" if include_domains else "omitted",
            "raw_events": "omitted",
            "legacy_unknown_host_buckets": (
                "included" if include_legacy_buckets else "excluded"
            ),
        },
    }


def _format_seconds(seconds: float) -> str:
    return str(timedelta(seconds=round(seconds)))


def _table(rows: List[dict], label_key: str, label: str) -> str:
    if not rows:
        return ""
    values = []
    for row in rows:
        value = row[label_key]
        if isinstance(value, list):
            value = " > ".join(value)
        values.append((value, _format_seconds(row["seconds"])))
    return tabulate(values, headers=[label, "Active time"])


def format_summary(summary: Summary) -> str:
    """Render a privacy-safe summary for humans without expanding sensitive data."""
    totals = summary["totals"]
    ratio = totals["categorized_ratio"] * 100
    sections = [
        "ActivityWatch privacy-safe summary",
        f"Range: {summary['range']['start']} to {summary['range']['end']}",
        f"Active time: {_format_seconds(totals['active_seconds'])}",
        f"Categorized: {ratio:.1f}%",
    ]

    for title, rows, key, label in (
        ("Categories", summary["categories"], "name", "Category"),
        ("Applications", summary["apps"], "app", "Application"),
        ("Domains", summary["domains"], "domain", "Domain"),
    ):
        table = _table(rows, key, label)
        if table:
            sections.extend((title, table))

    sections.append(
        "Redacted: window titles, full URLs, document names, message subjects, raw events"
    )
    return "\n\n".join(sections)
