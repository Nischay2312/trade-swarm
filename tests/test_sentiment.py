from __future__ import annotations

from swarm.sentiment import summarize_headlines


def test_sentiment_positive() -> None:
    s = summarize_headlines(["Company beats earnings; shares rally on strong growth"])
    assert s.score > 0
    assert s.pos_hits >= 1


def test_sentiment_negative() -> None:
    s = summarize_headlines(["Stock plunges after earnings miss; SEC probe mentioned"])
    assert s.score < 0
    assert s.neg_hits >= 1

