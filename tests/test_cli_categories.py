"""CLI category sources, with real Click callbacks and query builders."""

import json
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from aw_client import ActivityWatchClient, classes, cli

SAVED_CLASSES = [
    {
        "name": ["CustomWork"],
        "rule": {"type": "regex", "regex": "SyntheticEditor"},
    }
]


@pytest.mark.parametrize("command", ["report", "canonical"])
@pytest.mark.parametrize(
    "setting",
    [SAVED_CLASSES, None, [], "lookup-error", '["Work"]', '[{"name": ["A"]}]'],
)
@pytest.mark.parametrize(
    "options, expected",
    [
        ([], {"host": None, "port": None, "testing": False, "profile": None}),
        (
            ["--host", "aw.example.test", "--port", "7777"],
            {
                "host": "aw.example.test",
                "port": 7777,
                "testing": False,
                "profile": None,
            },
        ),
        (
            ["--testing"],
            {"host": None, "port": None, "testing": True, "profile": None},
        ),
        (
            ["--profile", "research"],
            {"host": None, "port": None, "testing": False, "profile": "research"},
        ),
    ],
)
def test_commands_resolve_categories_on_selected_client(
    monkeypatch, command, setting, options, expected
):
    selected = Mock(spec=ActivityWatchClient)
    if setting == "lookup-error":
        selected.get_setting.side_effect = RuntimeError(
            "synthetic unavailable settings"
        )
    else:
        selected.get_setting.side_effect = {"classes": setting}.get
    selected.query.return_value = []
    selected.get_buckets.return_value = {}
    # Distinct fallback client exposes accidental reconstruction, even when
    # environment inheritance happens to select the same profile.
    other = Mock(spec=ActivityWatchClient)
    other.get_setting.return_value = []
    factory = Mock(side_effect=[selected, other])
    monkeypatch.setattr(cli.aw_client, "ActivityWatchClient", factory)

    result = CliRunner().invoke(
        cli.main,
        options
        + [command, "fixture-host", "--start", "2026-10-01", "--stop", "2026-10-02"],
    )

    assert result.exit_code == 0, (result.output, result.exception)
    factory.assert_called_once_with(**expected, request_timeout=None)
    assert [call.args for call in selected.get_setting.call_args_list] == [
        ("classes",),
        ("always_active_pattern",),
    ]
    other.get_setting.assert_not_called()
    query = selected.query.call_args.args[0]
    if setting == SAVED_CLASSES:
        assert "CustomWork" in query
        assert "SyntheticEditor" in query
    elif setting == []:
        # An explicitly saved empty tree means "no categories", not defaults.
        assert "CustomWork" not in query
        assert "Google Docs|libreoffice|ReText" not in query
        assert "categorize(events, [])" in query
    else:
        assert "CustomWork" not in query
        assert "Google Docs|libreoffice|ReText" in query
    assert "aw-watcher-window_fixture-host" in query
    assert "aw-watcher-afk_fixture-host" in query
    assert selected.query.call_args.kwargs == {"cache": None, "name": None}


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize(
    "setting",
    [
        SAVED_CLASSES,
        json.dumps(SAVED_CLASSES),
        None,
        [],
        "[]",
        "not json",
        {},
        [1],
        '["Work"]',
        '[{"name": ["A"]}]',
        [{"name": "Work", "rule": {}}],
        [{"name": [1], "rule": {}}],
        [{"name": ["Work"], "rule": None}],
        "lookup-error",
    ],
)
def test_get_classes_compatibility(monkeypatch, standalone, setting):
    client = Mock(spec=ActivityWatchClient)
    if setting == "lookup-error":
        client.get_setting.side_effect = RuntimeError("synthetic unavailable settings")
    else:
        client.get_setting.return_value = setting
    factory = Mock(return_value=client)
    monkeypatch.setattr(classes.aw_client, "ActivityWatchClient", factory)

    actual = classes.get_classes() if standalone else classes.get_classes(client)

    if setting in (SAVED_CLASSES, json.dumps(SAVED_CLASSES)):
        assert actual == [(SAVED_CLASSES[0]["name"], SAVED_CLASSES[0]["rule"])]
    elif setting in ([], "[]"):
        # An explicitly saved empty tree means "no categories", matching
        # aw-webui and aw-server-rust (ActivityWatch/aw-server-rust#949).
        assert actual == []
    else:
        # Unset, invalid or unavailable settings fall back to the defaults.
        assert actual == classes.default_classes
    client.get_setting.assert_called_once_with("classes")
    assert factory.call_count == int(standalone)
