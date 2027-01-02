"""What the command line says when something is wrong: one line, no traceback."""

import json
from datetime import datetime, timezone
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict

import aw_client
import pytest
import requests
import tomlkit
from aw_client import cli
from aw_client import client as client_module
from aw_client.config import default_config
from click.testing import CliRunner

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
BUCKETS: Dict[str, dict] = {"aw-watcher-window_laptop": {}, "aw-watcher-afk_laptop": {}}


@pytest.fixture(autouse=True)
def own_folders(tmp_path, monkeypatch):
    """Each address gets a queue folder: keep them, and the config, off this computer."""
    # Windows refuses a second lock in one process too; a real command makes only one.
    monkeypatch.setattr(client_module, "SingleInstance", lambda name: object())
    monkeypatch.setattr(client_module, "get_data_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr(
        client_module, "load_config", lambda: tomlkit.parse(default_config)
    )
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **k: None
    )


@pytest.fixture
def server():
    """A server that lists two buckets and refuses everything else."""
    answer: Dict[str, Any] = {
        "status": 400,
        "body": json.dumps({"message": "No such function: nope"}),
    }

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, body = answer["status"], answer["body"]
            if self.path.endswith("/api/0/buckets/") and status == 400:
                status, body = answer.get("buckets", (200, json.dumps(BUCKETS)))
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    yield httpd.server_port, answer
    httpd.shutdown()
    httpd.server_close()


def run(port, *args):
    result = CliRunner().invoke(
        cli.main, ["--host", "127.0.0.1", "--port", str(port), *args]
    )
    # Anything but SystemExit would have been a traceback for the user.
    assert isinstance(result.exception, SystemExit), result.exception
    return result


@pytest.fixture
def query_file(tmp_path):
    path = tmp_path / "query.aw"
    path.write_text("RETURN = nope(1);")
    return str(path)


def test_server_not_running():
    # Bound but not listening: refused, and nobody else can take the port.
    with HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler, False) as closed:
        closed.server_bind()
        port = closed.socket.getsockname()[1]
        for command in (["buckets"], ["report", "laptop"], ["summary", "laptop"]):
            result = run(port, *command)
            assert result.exit_code == 1
            assert f"Can't reach ActivityWatch at http://127.0.0.1:{port}" in (
                result.output
            )


def test_server_says_why(server, query_file):
    result = run(server[0], "query", query_file)
    assert result.exit_code == 1
    assert "No such function: nope (HTTP 400)" in result.output


@pytest.mark.parametrize("body", ["", "<html>", "[]", "null", '{"error": 1}'])
def test_server_gives_no_reason(server, body):
    port, answer = server
    answer.update(status=502, body=body)
    assert "refused the request: HTTP 502\n" in run(port, "buckets").output


@pytest.mark.parametrize("command", ["report", "canonical", "summary"])
def test_unknown_computer_lists_the_known_ones(server, command):
    result = run(server[0], command, "lptop")
    assert result.exit_code == 1
    assert "for 'lptop'. Computers with data: laptop" in result.output


@pytest.mark.parametrize("command", ["report", "canonical"])
def test_known_computer_keeps_the_servers_reason(server, command):
    assert "No such function: nope" in run(server[0], command, "laptop").output


def test_failed_lookup_keeps_the_servers_reason(server):
    # Call the helper itself: a command that lists the buckets first (`report`)
    # never reaches the lookup with a query the server refused.
    port, answer = server
    answer["buckets"] = (500, "")
    client = aw_client.ActivityWatchClient(host="127.0.0.1", port=port)
    with pytest.raises(requests.HTTPError) as refused:
        cli._query_host(client, "lptop", "RETURN = nope(1);", [(NOW, NOW)])
    assert refused.value.response.status_code == 400


@pytest.mark.parametrize("zone", ["Nowhere/X", "Europe", "../x"])
def test_unknown_timezone(server, query_file, zone):
    for command in (["query", query_file], ["summary", "laptop"]):
        result = run(server[0], *command, "--timezone", zone)
        assert result.exit_code == 2
        assert f"unknown time zone '{zone}'" in result.output


@pytest.mark.parametrize("data", ["notjson", "[1]"])
def test_heartbeat_needs_a_json_object(server, data):
    result = run(server[0], "heartbeat", "bucket", data)
    assert result.exit_code == 2
    assert "JSON" in result.output


def test_missing_query_file(server):
    result = run(server[0], "query", "missing.aw")
    assert result.exit_code == 2
    assert "missing.aw" in result.output


def test_servers_reason_is_logged(server, query_file, caplog):
    run(server[0], "query", query_file)
    assert "Error message received: {'message': 'No such function: nope'}" in (
        caplog.text
    )
