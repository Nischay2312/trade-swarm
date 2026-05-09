"""Merged Finnhub feed: watchlist ``company-news`` + ``general`` category.

Dedupes on ``(source, id, url)`` so overlapping stories don't double-count."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Optional

from swarm.config import Config
from swarm.core import NewsItem, Symbol
from swarm.providers.base import NewsProvider


class FinnhubAggNewsProvider(NewsProvider):
    name = "finnhub_agg"

    def __init__(self, cfg: Config, *, general_limit: int = 40) -> None:
        from swarm.providers.finnhub_news import FinnhubNewsProvider

        env_key = getattr(cfg.providers, "finnhub_api_key_env", "FINNHUB_API_KEY")
        self._inner = FinnhubNewsProvider(api_key_env=env_key)
        self._general_limit = general_limit

    def search(
        self,
        query: str,
        since: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[NewsItem]:
        return self._inner.search(query, since=since, limit=limit)

    def feed(
        self,
        symbols: Iterable[Symbol],
        since: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[NewsItem]:
        want = limit * 3 if limit else 200
        per_sym = self._inner.feed(symbols, since=since, limit=max(want, 50))
        general = self._inner.search(
            "general",
            since=since,
            limit=min(self._general_limit, max(50, want // 4)),
        )
        merged: dict[tuple[str, str, str], NewsItem] = {}
        order: list[tuple[str, str, str]] = []

        def _key(n: NewsItem) -> tuple[str, str, str]:
            return (n.source, str(n.id), n.url)

        for n in per_sym + general:
            k = _key(n)
            if k in merged:
                continue
            merged[k] = n
            order.append(k)

        ordered = [merged[k] for k in order]
        if since is not None:
            ordered = [n for n in ordered if n.ts >= since]
        ordered.sort(key=lambda x: x.ts, reverse=True)
        return ordered[:limit] if limit else ordered

    def close(self) -> None:
        self._inner.close()
