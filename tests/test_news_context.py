"""News → journal → agent context (no live Finnhub; DB + build_context only)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from swarm.agents.orchestrator import build_context
from swarm.core import AssetClass, NewsItem, Symbol
from swarm.providers.base import Broker, MarketDataProvider
from swarm.storage import Journal
from swarm.storage.embeddings import build_embedder


@pytest.fixture()
def symbol() -> Symbol:
    return Symbol("AAPL", "NASDAQ", AssetClass.EQUITY, "USD")


def test_journal_roundtrips_tagged_news(symbol: Symbol, tmp_path) -> None:
    db = tmp_path / "n.db"
    j = Journal(db)
    try:
        n = NewsItem(
            id="art-1",
            ts=datetime(2026, 5, 7, 12, 0, tzinfo=timezone.utc),
            title="Test headline about AAPL",
            url="https://example.com/1",
            source="test",
            summary="Summary line",
            tickers=(symbol.ticker,),
        )
        assert j.upsert_news([n]) == 1
        got = j.recent_news_for(symbol.ticker, limit=10)
        assert len(got) == 1
        assert got[0].title == "Test headline about AAPL"
    finally:
        j.close()


def test_build_context_recent_news_from_journal(symbol: Symbol, tmp_path) -> None:
    db = tmp_path / "n2.db"
    j = Journal(db)
    try:
        j.upsert_news(
            [
                NewsItem(
                    id="b-2",
                    ts=datetime(2026, 5, 7, 15, 0, tzinfo=timezone.utc),
                    title="Earnings beat whisper",
                    url="https://example.com/2",
                    source="test",
                    summary="",
                    tickers=(symbol.ticker,),
                )
            ]
        )
        broker = MagicMock(spec=Broker)
        broker.list_positions.return_value = []
        market = MagicMock(spec=MarketDataProvider)
        market.name = "mock"
        market.get_bars.return_value = []
        emb = build_embedder("hash-stub", 256)
        ctx = build_context(
            symbol=symbol,
            journal=j,
            broker=broker,
            market=market,
            embedder=emb,
            cfg=None,
        )
        news = ctx.get("recent_news") or []
        assert any("Earnings beat whisper" in x.get("title", "") for x in news)
        assert "recent_bars" in ctx
    finally:
        j.close()
