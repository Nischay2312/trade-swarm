"""Finnhub watchlist feed: foreign listing handling (free tier)."""

from __future__ import annotations

import pytest

from swarm.core import Symbol
from swarm.providers.finnhub_news import FinnhubNewsProvider


def test_feed_skips_tsx_dot_to_no_company_news_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Free-tier Finnhub often returns 403 for ``*.TO``; never call /company-news for them."""
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key-for-unit-tests")
    requested_symbols: list[str] = []

    def _capture_get(self: FinnhubNewsProvider, path: str, params: dict) -> list[dict]:
        if path == "/company-news":
            requested_symbols.append(str(params.get("symbol", "")))
        return []

    monkeypatch.setattr(FinnhubNewsProvider, "_get", _capture_get)

    prov = FinnhubNewsProvider()
    try:
        prov.feed(
            [
                Symbol(ticker="SHOP.TO"),
                Symbol(ticker="shop.to"),
                Symbol(ticker="  SHOP.TO  "),
                Symbol(ticker="AAPL"),
            ],
            limit=10,
        )
    finally:
        prov.close()

    assert "SHOP.TO" not in requested_symbols and "shop.to" not in requested_symbols
    assert "AAPL" in requested_symbols


def test_feed_skips_tsxv_dot_v_no_company_news_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key-for-unit-tests")
    requested_symbols: list[str] = []

    def _capture_get(self: FinnhubNewsProvider, path: str, params: dict) -> list[dict]:
        if path == "/company-news":
            requested_symbols.append(str(params.get("symbol", "")))
        return []

    monkeypatch.setattr(FinnhubNewsProvider, "_get", _capture_get)

    prov = FinnhubNewsProvider()
    try:
        prov.feed([Symbol(ticker="FOO.V"), Symbol(ticker="MSFT")], limit=10)
    finally:
        prov.close()

    assert "FOO.V" not in requested_symbols
    assert "MSFT" in requested_symbols
