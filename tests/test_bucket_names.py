"""The name of a bucket ends in the name of the computer, and a Mac may be called "Mac #2"."""

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import unquote, urlsplit

import pytest
from aw_core.models import Event

from aw_client import ActivityWatchClient
from aw_client import client as client_module


@pytest.fixture
def server():
    """Answers every request and notes the bucket it was for, like the real servers do."""

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            path = urlsplit(self.path).path
            self.server.buckets.append(unquote(path.split("/")[4]))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = b"0" if path.endswith(("/count", "/delete")) else b"[]"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_DELETE = answer

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.buckets = []
    Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "computer",
    [
        "Annas-Mac.local",
        "Test Mac",
        "Anna’s Mac",
        "Mac #2",
        "What? Mac",
        "50%25",
        "A/B",
    ],
)
def test_requests_reach_the_bucket_of_any_computer(server, monkeypatch, computer):
    monkeypatch.setattr(client_module, "SingleInstance", lambda name: object())
    client = ActivityWatchClient(
        "test-bucket-names", testing=True, host="127.0.0.1", port=server.server_port
    )
    bucket = f"aw-watcher-afk_{computer}"
    event = Event(timestamp=datetime.now(timezone.utc), data={"status": "not-afk"})

    client.create_bucket(bucket, "afkstatus")
    client.heartbeat(bucket, event, pulsetime=60)
    client.insert_events(bucket, [event])
    client.get_events(bucket)
    client.get_eventcount(bucket)
    client.delete_event(bucket, 1)
    client.delete_events(bucket, [1])
    client.export_bucket(bucket)
    client.delete_bucket(bucket, force=True)

    assert server.buckets == [bucket] * 9
