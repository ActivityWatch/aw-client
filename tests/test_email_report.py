"""Run the example the way its docstring says, with the mail server replaced."""

import io
from pathlib import Path
import runpy
import smtplib

import pytest

EXAMPLE = Path(__file__).parent.parent / "examples" / "email_report.py"
REPORT = "Application    Active time\nA <b> & Ü       1:10:00\n"


class FakeServer:
    sent: list = []

    def __init__(self, server, port, timeout=None, context=None):
        self.calls: list = [(type(self).__name__, server, port)]
        self.context = context

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def starttls(self, context=None):
        self.calls.append("starttls")
        self.context = context

    def login(self, username, password):
        # A server with a wrong certificate must not get the password
        assert self.context.check_hostname
        self.calls.append((username, password))

    def send_message(self, msg):
        FakeServer.sent.append((self.calls, msg))


class Plain(FakeServer):
    pass


class Tls(FakeServer):
    pass


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(FakeServer, "sent", [])
    monkeypatch.setattr(smtplib, "SMTP", Plain)
    monkeypatch.setattr(smtplib, "SMTP_SSL", Tls)

    def _run(stdin=REPORT, **env):
        defaults = {
            "EMAIL_TO": "me@example.org",
            "SMTP_SERVER": "smtp.example.org",
            "SMTP_USERNAME": "login@example.org",
            "SMTP_PASSWORD": "secret",
            "SMTP_PORT": "",
            "EMAIL_FROM": "",
        }
        for name, value in {**defaults, **env}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        runpy.run_path(str(EXAMPLE), run_name="__main__")
        return FakeServer.sent

    return _run


def test_goes_to_the_person_who_set_it_up(run):
    [(calls, msg)] = run()
    assert msg["To"] == "me@example.org"
    assert msg["From"] == "login@example.org"
    assert msg["Cc"] is None and msg["Bcc"] is None
    assert calls == [("Tls", "smtp.example.org", 465), ("login@example.org", "secret")]


def test_report_is_readable_as_text_and_html(run):
    [(_, msg)] = run()
    assert msg.get_body(("plain",)).get_content() == REPORT
    assert (
        "A &lt;b&gt; &amp; Ü       1:10:00\n" in msg.get_body(("html",)).get_content()
    )


def test_other_ports_encrypt_before_the_password(run):
    [(calls, _)] = run(SMTP_PORT="587")
    assert calls == [
        ("Plain", "smtp.example.org", 587),
        "starttls",
        ("login@example.org", "secret"),
    ]


@pytest.mark.parametrize(
    "stdin, env, message",
    [
        (REPORT, {"EMAIL_TO": ""}, "EMAIL_TO"),
        (REPORT, {"SMTP_USERNAME": "login"}, "EMAIL_FROM"),
        (REPORT, {"SMTP_PORT": "587s"}, "SMTP_PORT"),
        (REPORT, {"SMTP_PORT": "70000"}, "SMTP_PORT"),
        (REPORT, {"SMTP_PASSWORD": "lösen"}, "SMTP_PASSWORD"),
        (REPORT, {"EMAIL_TO": "me@example.org\nyou@example.org"}, "Not sent"),
        # `aw-client summary` failed: cron would send an empty mail every week
        ("\n", {}, "empty"),
    ],
)
def test_sends_nothing_and_says_why(run, stdin, env, message):
    with pytest.raises(SystemExit, match=message):
        run(stdin, **env)
    assert FakeServer.sent == []
