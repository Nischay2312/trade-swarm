"""Discord `/time` formatter."""

from datetime import datetime, timezone

from swarm.discord_bot import format_time_slash_reply


def test_time_utc_only() -> None:
    fixed = datetime(2026, 5, 8, 12, 34, 56, tzinfo=timezone.utc)
    body, err = format_time_slash_reply(utc_now=fixed, tz_name=None)
    assert err is None
    assert "**UTC:** `2026-05-08T12:34:56+00:00`" in body
    assert "America" not in body


def test_time_with_valid_tz() -> None:
    fixed = datetime(2026, 5, 8, 12, 34, 56, tzinfo=timezone.utc)
    body, err = format_time_slash_reply(utc_now=fixed, tz_name="America/Toronto")
    assert err is None
    assert "**UTC:** `2026-05-08T12:34:56+00:00`" in body
    assert "**America/Toronto:** `" in body


def test_time_invalid_tz() -> None:
    fixed = datetime(2026, 5, 8, 12, 34, 56, tzinfo=timezone.utc)
    body, err = format_time_slash_reply(utc_now=fixed, tz_name="Not/AZone")
    assert body == ""
    assert err is not None
    assert "Unknown timezone" in err
