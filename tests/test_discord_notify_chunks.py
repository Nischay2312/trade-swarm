"""Discord notify chunking for long maintainer messages."""

from __future__ import annotations

from swarm.alerts.discord_bot_notify import split_discord_chunks


def test_split_empty() -> None:
    assert split_discord_chunks("", 100, 100) == []
    assert split_discord_chunks("   ", 100, 100) == []


def test_split_single_short() -> None:
    assert split_discord_chunks("hi", 2000, 2000) == ["hi"]


def test_split_respects_first_limit() -> None:
    a230 = "x" * 230
    chunks = split_discord_chunks(a230 + "y" * 300, first_limit=230, rest_limit=2000)
    assert len(chunks) >= 2
    assert chunks[0] == a230


def test_split_prefers_newline() -> None:
    line = "word " * 200  # long line
    text = (line + "\n") * 30
    chunks = split_discord_chunks(text, first_limit=400, rest_limit=400)
    assert len(chunks) >= 2
    assert all(len(c) <= 400 for c in chunks[:-1])
