"""Offline coverage for the dataframe example."""

from typing import Any

import pandas as pd
import pytest

import load_dataframe


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_empty_and_ordinary_results(monkeypatch, tmp_path, export, empty):
    events = (
        []
        if empty
        else [
            {
                "timestamp": "2026-10-30T08:00:00Z",
                "duration": 60,
                "data": {"$category": ["Work"], "app": "editor"},
            }
        ]
    )

    class Client:
        def query(self, *_):
            return [{"events": events}]

    monkeypatch.setattr(load_dataframe, "ActivityWatchClient", Client)
    monkeypatch.setattr(load_dataframe, "build_query", lambda _: "synthetic query")
    monkeypatch.setattr("builtins.input", lambda _: "y" if export else "n")
    frames = []
    monkeypatch.setattr("builtins.print", lambda value: frames.append(value))
    monkeypatch.chdir(tmp_path)
    load_dataframe.main()

    frame = next(value for value in frames if isinstance(value, pd.DataFrame))
    assert frame.index.name == "timestamp"
    assert len(frame) == len(events)
    assert str(frame.index.tz) == "UTC"
    assert "duration" in frame.columns
    assert pd.api.types.is_timedelta64_dtype(frame["duration"])
    if not empty:
        assert frame["$category"].tolist() == ["Work"]
        assert frame["duration"].iloc[0] == pd.Timedelta(seconds=60)
    output = tmp_path / "output.csv"
    assert output.exists() == export
    if export:
        assert output.read_text() == frame.to_csv()
        assert output.read_text().startswith("timestamp,duration,")


@pytest.mark.parametrize(
    "hostnames, expected",
    [
        ({"firefox": "laptop", "chrome": "other"}, ["firefox"]),
        ({"firefox": "laptop", "chrome": "unknown"}, ["firefox"]),
        ({"firefox": "unknown", "chrome": "other"}, ["firefox"]),
        ({"chrome": "other"}, []),
        ({"firefox": "laptop", "chrome": None}, ["firefox"]),
    ],
)
def test_query_uses_saved_categories_and_browsers(monkeypatch, hostnames, expected):
    class Client:
        def get_buckets(self):
            buckets = {
                f"aw-watcher-web-{browser}": {
                    "id": f"aw-watcher-web-{browser}",
                    "type": "web.tab.current",
                    "hostname": hostname,
                }
                for browser, hostname in hostnames.items()
            }
            window = "aw-watcher-window_laptop"
            for bucket in buckets.values():
                if bucket["hostname"] is None:
                    del bucket["hostname"]
            buckets[window] = {
                "id": window,
                "type": "currentwindow",
                "hostname": "laptop",
            }
            return buckets

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(load_dataframe.socket, "gethostname", lambda: "laptop")
    saved = [(["My own category"], {"type": "regex", "regex": "report"})]
    monkeypatch.setattr(load_dataframe, "get_classes", lambda: saved)

    client: Any = Client()
    query = load_dataframe.build_query(client)

    assert "My own category" in query
    assert "Social Media" not in query  # one of the built-in categories
    for browser in hostnames:
        assert (f"aw-watcher-web-{browser}" in query) == (browser in expected)


def test_default_categories_when_the_released_client_finds_none(monkeypatch):
    def get_classes():
        raise TypeError("'NoneType' object is not iterable")

    monkeypatch.setattr(load_dataframe, "get_classes", get_classes)
    assert load_dataframe.categories() == load_dataframe.default_classes
