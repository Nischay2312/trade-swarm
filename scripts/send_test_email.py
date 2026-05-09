#!/usr/bin/env python3
"""Send a one-off test email over SMTP.

Use this to prove your machine/network can reach an SMTP relay before relying
on any automation. Loads secrets from environment variables — **never**
commit passwords to git.

**Gmail / Google Workspace (typical)**

1. Enable 2FA on the Google account.
2. Create an **App password**: Google Account → Security → App passwords.
3. In ``.env`` (or export in the shell)::

       SMTP_HOST=smtp.gmail.com
       SMTP_PORT=587
       SMTP_USER=you@gmail.com
       SMTP_PASSWORD=xxxx xxxx xxxx xxxx
       EMAIL_FROM=you@gmail.com
       EMAIL_TO=recipient@example.com

4. Run::

       python scripts/send_test_email.py

**Other providers** — set ``SMTP_HOST`` / ``SMTP_PORT`` to their docs (Outlook,
SendGrid SMTP relay, etc.). Port ``465`` uses implicit SSL; ``587`` uses STARTTLS.

If this fails from Cursor’s cloud/agent runtime, run the same script **on your
PC** — many hosted environments block outbound SMTP.
"""

from __future__ import annotations

import argparse
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from pathlib import Path

# Load repo-root .env when present (same pattern as swarm.config).
try:
    from dotenv import load_dotenv

    _repo = Path(__file__).resolve().parents[1]
    load_dotenv(_repo / ".env")
except ImportError:
    pass


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


def build_message(*, subject: str, body: str, mail_from: str, mail_to: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = mail_to
    msg.set_content(body)
    return msg


def send(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    mail_from: str,
    mail_to: str,
    subject: str,
    body: str,
) -> None:
    msg = build_message(subject=subject, body=body, mail_from=mail_from, mail_to=mail_to)

    if port == 465:
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
        return

    with smtplib.SMTP(host, port, timeout=60) as smtp:
        smtp.ehlo()
        if port != 25:
            ctx = ssl.create_default_context()
            smtp.starttls(context=ctx)
            smtp.ehlo()
        smtp.login(user, password)
        smtp.send_message(msg)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Send one SMTP test email (env-configured).")
    p.add_argument(
        "--to",
        default=_env("EMAIL_TO"),
        help="Recipient (default: EMAIL_TO env)",
    )
    p.add_argument(
        "--subject",
        default="trading-swarm SMTP test",
        help="Subject line",
    )
    args = p.parse_args(argv)

    host = _env("SMTP_HOST", "smtp.gmail.com")
    port_str = _env("SMTP_PORT", "587")
    user = _env("SMTP_USER")
    password = _env("SMTP_PASSWORD")
    mail_from = _env("EMAIL_FROM") or user
    mail_to = args.to

    if not host or not user or not password:
        print(
            "Missing SMTP_HOST / SMTP_USER / SMTP_PASSWORD.\n"
            "Set them in .env or export in the shell, then retry.",
            file=sys.stderr,
        )
        return 2
    if not mail_from or not mail_to:
        print(
            "Missing sender or recipient.\n"
            "Set EMAIL_FROM and EMAIL_TO (or pass --to you@domain).",
            file=sys.stderr,
        )
        return 2

    try:
        port = int(port_str or "587")
    except ValueError:
        print(f"Invalid SMTP_PORT: {port_str!r}", file=sys.stderr)
        return 2

    body = (
        "This is a test message from trading-swarm/scripts/send_test_email.py\n\n"
        "If you read this in your inbox, SMTP from this machine works.\n"
    )

    print(f"Connecting {host}:{port} as {user!r}…")
    try:
        send(
            host=host,
            port=port,
            user=user,
            password=password,
            mail_from=mail_from,
            mail_to=mail_to,
            subject=args.subject,
            body=body,
        )
    except OSError as e:
        print(f"Network/socket error: {e}", file=sys.stderr)
        return 3
    except smtplib.SMTPException as e:
        print(f"SMTP error: {e}", file=sys.stderr)
        return 4

    print(f"Sent OK → {mail_to!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
