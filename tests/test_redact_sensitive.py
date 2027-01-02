"""Offline regressions for the interactive redaction example."""

import importlib.util
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aw_core import Event


@pytest.fixture
def redact():
    path = Path(__file__).resolve().parents[1] / "examples" / "redact_sensitive.py"
    spec = importlib.util.spec_from_file_location("redact_sensitive", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LocalClient:
    def __init__(self, fail_insert=False, fail_delete=False):
        self.fail_insert = fail_insert
        self.fail_delete = fail_delete
        self.events = [
            Event(
                id=7,
                timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                duration=1,
                data={"title": "secret", "url": "public"},
            )
        ]
        self.writes = []

    def get_buckets(self):
        return {"test": {}}

    def get_events(self, bucket_id, limit=-1):
        return deepcopy(self.events)

    def delete_event(self, bucket_id, event_id):
        if self.fail_delete:
            raise OSError("injected delete failure")
        self.writes.append("delete")
        self.events = [e for e in self.events if e.id != event_id]

    def insert_event(self, bucket_id, event):
        if self.fail_insert:
            raise OSError("injected insert failure")
        self.writes.append("insert")
        assert event.id is None, "redacted copy must be inserted with a fresh ID"
        self.events.append(event)


def _run_wet(redact, monkeypatch, client):
    monkeypatch.setattr(redact, "aw", client, raising=False)
    monkeypatch.setattr(redact, "DRYRUN", False)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    redact._redact_bucket("test", "secret")


def test_wet_inserts_redacted_copy_then_deletes_original(redact, monkeypatch):
    client = LocalClient()
    original = deepcopy(client.events[0])

    _run_wet(redact, monkeypatch, client)

    assert client.writes == ["insert", "delete"]
    assert len(client.events) == 1
    (remaining,) = client.events
    assert remaining.data == {"title": redact.REDACTED, "url": "public"}
    assert (remaining.timestamp, remaining.duration) == (
        original.timestamp,
        original.duration,
    )


def test_wet_insert_failure_preserves_original(redact, monkeypatch):
    client = LocalClient(fail_insert=True)
    before = deepcopy(client.events)

    with pytest.raises(OSError, match="injected insert failure"):
        _run_wet(redact, monkeypatch, client)

    assert client.events == before
    assert client.writes == []


def test_wet_delete_failure_keeps_both_and_reports(redact, monkeypatch, capsys):
    client = LocalClient(fail_delete=True)

    with pytest.raises(OSError, match="injected delete failure"):
        _run_wet(redact, monkeypatch, client)

    assert [e.data["title"] for e in client.events] == ["secret", redact.REDACTED]
    assert "delete it manually" in capsys.readouterr().out


def test_regex_input_preserves_nondigit_class(redact, monkeypatch):
    client = LocalClient()
    answers = iter(["test", "regex", r"\D+", ""])
    selected = []
    monkeypatch.setattr("sys.argv", ["redact_sensitive.py"])
    monkeypatch.setattr(redact, "ActivityWatchClient", lambda *_, **__: client)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(
        redact, "_redact_bucket", lambda _, pattern, __: selected.append(pattern)
    )

    redact.main()

    event = deepcopy(client.events[0])
    event.data = {"title": "12345"}
    assert not redact._check_event(event, selected[0])
    assert redact._redact_event(event, selected[0]).data == event.data


@pytest.mark.parametrize(
    "expression,title,matched",
    [
        (r"\D+", "12345", False),
        (r"\D+", "SECRET", True),
        (r"\S+", "   ", False),
        (r"\S+", "12345", True),
        (r"[A-Z]+", "secret", True),
        (r"(?-i:SECRET)", "secret", False),
        (r"(?-i:SECRET)", "SECRET", True),
        (r"^", "12345", True),
    ],
)
def test_regex_selection_and_preview_agree(redact, expression, title, matched):
    event = LocalClient().events[0]
    event.data = {"title": title, "count": 5}
    before = deepcopy(event)
    pattern = re.compile(expression, re.IGNORECASE)

    assert redact._check_event(event, pattern) is matched
    assert redact._find_sensitive([event], pattern) == ({7} if matched else set())
    after = redact._redact_event(event, pattern)
    assert after.data == {
        "title": redact.REDACTED if matched else title,
        "count": 5,
    }
    assert event == before
    assert (after.id, after.timestamp, after.duration) == (
        event.id,
        event.timestamp,
        event.duration,
    )


@pytest.mark.parametrize("wet,confirmation", [(False, "y"), (True, ""), (True, "n")])
def test_dry_run_and_confirmation_do_not_write(redact, monkeypatch, wet, confirmation):
    client = LocalClient()
    before = deepcopy(client.events)
    monkeypatch.setattr(redact, "aw", client, raising=False)
    monkeypatch.setattr(redact, "DRYRUN", not wet)
    monkeypatch.setattr("builtins.input", lambda _: confirmation)

    redact._redact_bucket("test", "secret")

    assert client.events == before
    assert client.writes == []


def test_main_defaults_to_dry_run_and_warns_about_raw_output(
    redact, monkeypatch, capsys
):
    client = LocalClient()
    answers = iter(["test", "string", "SeCrEt", "", "y"])
    monkeypatch.setattr(redact, "DRYRUN", False)
    monkeypatch.setattr("sys.argv", ["redact_sensitive.py"])
    monkeypatch.setattr(redact, "ActivityWatchClient", lambda *_, **__: client)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))

    redact.main()

    assert redact.DRYRUN is True
    assert client.writes == []
    output = capsys.readouterr().out
    assert "Found 1 sensitive events" in output
    assert "'title': 'REDACTED'" in output
    assert "captured logs are not sanitized" in output


def _run_main(redact, monkeypatch, client, *args):
    """Answer the questions as somebody who wants every text gone."""
    opened = []
    answers = iter(["*", "regex", ".", "", "y"])
    monkeypatch.setattr("sys.argv", ["redact_sensitive.py", *args])

    def connect(*_, testing):
        opened.append(testing)
        return client

    monkeypatch.setattr(redact, "ActivityWatchClient", connect)
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    redact.main()
    return opened


@pytest.mark.parametrize("fields", [["title"], ["title", "url"]])
def test_field_removes_every_such_text_and_keeps_the_rest(redact, monkeypatch, fields):
    client = LocalClient()
    before = {"app": "vlc", "title": "secret", "url": "secret"}
    client.events[0].data = dict(before)
    args = [arg for field in fields for arg in ("--field", field)]

    _run_main(redact, monkeypatch, client, "--wet", *args)

    (event,) = client.events
    assert event.data == {**before, **dict.fromkeys(fields, redact.REDACTED)}


def test_second_run_leaves_redacted_events_alone(redact, monkeypatch):
    client = LocalClient()
    client.events[0].data = {"app": "vlc", "title": redact.REDACTED}

    _run_main(redact, monkeypatch, client, "--wet", "--field", "title")

    assert client.writes == []


def test_uses_the_real_server_and_changes_nothing_by_default(redact, monkeypatch):
    client = LocalClient()

    assert _run_main(redact, monkeypatch, client) == [False]
    assert client.writes == []
    assert _run_main(redact, monkeypatch, client, "--testing") == [True]


def test_time_recorded_while_the_question_waits_is_kept(redact, monkeypatch):
    client = LocalClient()
    monkeypatch.setattr(redact, "aw", client, raising=False)
    monkeypatch.setattr(redact, "DRYRUN", False)

    def answer_late(_):
        client.events[0].duration = timedelta(seconds=600)
        return "yes"

    monkeypatch.setattr("builtins.input", answer_late)
    redact._redact_bucket("test", "secret")

    (event,) = client.events
    assert event.data["title"] == redact.REDACTED
    assert event.duration.total_seconds() == 600


def test_mistyped_field_is_named(redact, monkeypatch, capsys):
    client = LocalClient()

    _run_main(redact, monkeypatch, client, "--wet", "--field", "Title")

    assert client.writes == []
    assert "No Title here, only: title, url" in capsys.readouterr().out


def test_one_mistyped_field_is_named_before_the_question(redact, monkeypatch, capsys):
    """The titles were removed, and nothing said that the addresses were not."""
    client = LocalClient()
    monkeypatch.setattr(redact, "aw", client, raising=False)

    shown_before_question = []

    def answer(_):
        shown_before_question.append(capsys.readouterr().out)
        return "n"

    monkeypatch.setattr("builtins.input", answer)
    redact._redact_bucket("test", "secret", ["title", "Url"])

    (shown,) = shown_before_question
    assert "No Url here, only: title, url" in shown
