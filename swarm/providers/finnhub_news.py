"""Finnhub news provider.

Free tier (https://finnhub.io) gives us:

* ``/news?category=general`` — broad market news, capped at ~100 latest items.
* ``/company-news?symbol=AAPL&from=YYYY-MM-DD&to=YYYY-MM-DD`` — per-ticker
  feed. This is what the daemon's news job uses for watchlist tickers.

Auth is via ``X-Finnhub-Token`` header. We read the token from the env var
named in ``cfg.providers.finnhub_api_key_env`` (default ``FINNHUB_API_KEY``)
so secrets never end up in ``config.toml``.

Why Finnhub instead of Marketaux:

* Has a real per-ticker endpoint (Marketaux requires building filter strings).
* Free tier is generous and stable for personal use.
* Native ticker tagging on each article — saves a heuristic NER pass.

If the key is missing we raise ``ProviderError`` at construction time so the
daemon falls back loudly rather than silently emitting empty feeds.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

import httpx

from swarm.core import NewsItem, Symbol
from swarm.providers.base import NewsProvider, ProviderError


_BASE_URL = "https://finnhub.io/api/v1"


@dataclass
class _FinnhubArticle:
    """Subset of Finnhub's response we actually use. Keeps JSON parsing
    confined to one place; everything else operates on dataclasses."""

    article_id: str
    headline: str
    summary: str
    source: str
    url: str
    datetime_unix: int
    related: str  # comma-separated ticker hint (sometimes empty)


class FinnhubNewsProvider(NewsProvider):
    name = "finnhub"

    def __init__(
        self,
        *,
        api_key_env: str = "FINNHUB_API_KEY",
        timeout_sec: float = 15.0,
        max_per_symbol: int = 25,
    ) -> None:
        self._api_key_env = api_key_env
        api_key = os.environ.get(api_key_env, "").strip()
        if not api_key:
            raise ProviderError(
                f"FinnhubNewsProvider requires {api_key_env!r} to be set in the "
                "environment. Get a free key at https://finnhub.io/."
            )
        self._api_key = api_key
        self._timeout = timeout_sec
        self._max_per_symbol = max_per_symbol
        # Persistent client — slightly cheaper than spinning one per call,
        # and httpx pools connections nicely for the same host.
        self._client = httpx.Client(
            base_url=_BASE_URL,
            timeout=timeout_sec,
            headers={"X-Finnhub-Token": api_key, "Accept": "application/json"},
        )

    # ------------------------------------------------------------------
    # Internal HTTP
    # ------------------------------------------------------------------

    def _get(self, path: str, params: dict) -> list[dict]:
        try:
            r = self._client.get(path, params=params)
        except httpx.HTTPError as e:
            raise ProviderError(f"finnhub network error: {e}") from e

        if r.status_code == 401:
            raise ProviderError(
                "finnhub: unauthorized — check FINNHUB_API_KEY"
            )
        if r.status_code == 429:
            # Free tier is 60 req/min; the daemon's news job runs every few
            # minutes so we shouldn't normally hit this. If we do, log + bail
            # rather than blocking the loop.
            raise ProviderError("finnhub: rate limited (HTTP 429)")
        if r.status_code >= 500:
            raise ProviderError(f"finnhub: server error {r.status_code}")
        if r.status_code != 200:
            raise ProviderError(
                f"finnhub: HTTP {r.status_code}: {r.text[:200]}"
            )
        try:
            payload = r.json()
        except ValueError as e:
            raise ProviderError(f"finnhub: invalid JSON: {e}") from e

        # Finnhub sometimes returns a dict like {"error": "..."} on bad input.
        if isinstance(payload, dict) and payload.get("error"):
            raise ProviderError(f"finnhub: {payload['error']}")
        if not isinstance(payload, list):
            return []
        return payload

    @staticmethod
    def _parse(article: dict, fallback_ticker: Optional[str] = None) -> _FinnhubArticle:
        return _FinnhubArticle(
            article_id=str(article.get("id") or article.get("uuid") or article.get("url") or ""),
            headline=str(article.get("headline") or article.get("title") or ""),
            summary=str(article.get("summary") or ""),
            source=str(article.get("source") or "finnhub"),
            url=str(article.get("url") or ""),
            datetime_unix=int(article.get("datetime") or 0),
            related=str(article.get("related") or fallback_ticker or ""),
        )

    @staticmethod
    def _to_news_item(a: _FinnhubArticle, *, default_tickers: tuple[str, ...] = ()) -> NewsItem:
        ts = datetime.fromtimestamp(a.datetime_unix, tz=timezone.utc) if a.datetime_unix else datetime.now(timezone.utc)
        related = [t.strip().upper() for t in a.related.split(",") if t.strip()]
        if not related:
            related = list(default_tickers)
        return NewsItem(
            id=a.article_id or a.url,
            ts=ts,
            title=a.headline or "(no title)",
            url=a.url,
            source=a.source or "finnhub",
            summary=a.summary,
            tickers=tuple(related),
        )

    # ------------------------------------------------------------------
    # NewsProvider interface
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        since: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[NewsItem]:
        # Finnhub's free /news endpoint is by *category*, not free-text. We
        # treat the query as a category if it looks like one ("general",
        # "forex", "crypto", "merger"), otherwise fall back to general and
        # let the caller post-filter on title.
        category = query.strip().lower() if query else "general"
        valid = {"general", "forex", "crypto", "merger"}
        if category not in valid:
            category = "general"

        raw = self._get("/news", {"category": category})
        items = [self._to_news_item(self._parse(a)) for a in raw[:limit]]
        if since is not None:
            items = [n for n in items if n.ts >= since]
        return items

    def feed(
        self,
        symbols: Iterable[Symbol],
        since: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[NewsItem]:
        # Daemon calls this with the watchlist; we hit /company-news per
        # symbol. Trade-off: more requests, but each one is small and gives
        # us pre-tagged tickers.
        end = datetime.now(timezone.utc)
        start = since or (end - timedelta(days=2))
        out: list[NewsItem] = []
        seen_ids: set[str] = set()

        for sym in symbols:
            ticker = sym.ticker.strip().upper()
            # Finnhub free tier often returns HTTP 403 for Canadian listings (TSX ``*.TO``,
            # TSXV ``*.V``). Skip — general /news still covers broad flow.
            if ticker.endswith(".TO") or ticker.endswith(".V"):
                continue
            try:
                raw = self._get(
                    "/company-news",
                    {
                        "symbol": ticker,
                        "from": start.date().isoformat(),
                        "to": end.date().isoformat(),
                    },
                )
            except ProviderError:
                # Per-symbol failures shouldn't take the whole feed down.
                continue

            for a in raw[: self._max_per_symbol]:
                parsed = self._parse(a, fallback_ticker=ticker)
                if not parsed.article_id and not parsed.url:
                    continue
                key = parsed.article_id or parsed.url
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                out.append(self._to_news_item(parsed, default_tickers=(ticker,)))

            # Polite pacing for the free tier (60 req/min hard cap).
            time.sleep(0.05)

        if since is not None:
            out = [n for n in out if n.ts >= since]
        out.sort(key=lambda n: n.ts, reverse=True)
        return out[:limit] if limit else out

    def close(self) -> None:  # pragma: no cover - lifecycle
        try:
            self._client.close()
        except Exception:
            pass
