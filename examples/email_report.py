"""
Emails you a report: whatever it gets on stdin, for example the output of `aw-client summary`.

Set these environment variables (your email provider's help pages list its SMTP server):

  EMAIL_TO       who gets the report
  SMTP_SERVER    for example smtp.example.org
  SMTP_USERNAME  usually your email address
  SMTP_PASSWORD  many providers want an "app password" here, not your normal one
  SMTP_PORT      optional, default 465. With any other port, such as 587, STARTTLS is used.
  EMAIL_FROM     optional, needed if your SMTP_USERNAME is not an email address

`aw-client summary` is newer than aw-client 0.5.15. If you don't have it yet:

  $ pip install "aw-client @ https://github.com/ActivityWatch/aw-client/archive/master.zip"

The last 24 hours, with the time per category, app and website, but no window titles:

  $ aw-client summary "$(hostname)" | python3 examples/email_report.py

The last seven days (on macOS, write `date -v-7d +%F`):

  $ aw-client summary "$(hostname)" --start "$(date -d '7 days ago' +%F)" | python3 examples/email_report.py

To get it regularly, put the variables and that line into a script, and start the script from
cron, a systemd timer or the Windows Task Scheduler. (Directly in a crontab, a % ends the line.)
"""

import html
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Not sent: the environment variable {name} is not set")
    return value


def create_msg(sender: str, receiver: str, subject: str, text: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = receiver
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(text)
    # The columns of a table only line up in a fixed-width font
    msg.add_alternative(f"<pre>{html.escape(text)}</pre>", subtype="html")
    return msg


def send(
    msg: EmailMessage, server: str, port: int, username: str, password: str
) -> None:
    # Without a context, smtplib doesn't check whose server gets the password
    context = ssl.create_default_context()
    smtp: smtplib.SMTP
    if port == 465:
        smtp = smtplib.SMTP_SSL(server, port, timeout=60, context=context)
    else:
        smtp = smtplib.SMTP(server, port, timeout=60)
    with smtp:
        if port != 465:
            smtp.starttls(context=context)
        smtp.login(username, password)
        smtp.send_message(msg)


def main() -> None:
    receiver = require_env("EMAIL_TO")
    server = require_env("SMTP_SERVER")
    username = require_env("SMTP_USERNAME")
    password = require_env("SMTP_PASSWORD")
    port = os.environ.get("SMTP_PORT", "").strip() or "465"
    if not (port.isdecimal() and 0 < int(port) < 65536):
        sys.exit(f"Not sent: SMTP_PORT should be a number such as 587, not {port!r}")
    if not (username + password).isascii():
        sys.exit(
            "Not sent: SMTP_USERNAME or SMTP_PASSWORD has a letter that can't be used to log in, such as ä"
        )
    sender = os.environ.get("EMAIL_FROM") or username
    if "@" not in sender:
        sys.exit("Not sent: set EMAIL_FROM, SMTP_USERNAME is not an email address")

    text = sys.stdin.read()
    if not text.strip():
        sys.exit("Not sent: the report is empty, see the error above")

    try:
        msg = create_msg(sender, receiver, "Your ActivityWatch report", text)
        send(msg, server, int(port), username, password)
    except (OSError, ValueError, smtplib.SMTPException) as e:
        sys.exit(f"Not sent: {e}")
    print(f"Sent to {receiver}")


if __name__ == "__main__":
    main()
