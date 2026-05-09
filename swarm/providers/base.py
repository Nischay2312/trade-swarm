"""Abstract adapter interfaces.

Concrete adapters (yfinance, Alpaca, IBKR, Marketaux, …) implement these.
The contract is intentionally small: get bars, get a quote, search news,
submit/cancel orders, read account state. Anything beyond that belongs in
adapter-specific code, not in the interface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Iterable, Optional

from swarm.core import (
    AccountSnapshot,
    Bar,
    Fill,
    NewsItem,
    Order,
    Position,
    Quote,
    Symbol,
    Timeframe,
)


class ProviderError(Exception):
    """Raised by adapters for non-retryable provider-side problems
    (bad symbol, auth, rate limit exceeded after backoff, etc.).
    """


class BrokerError(ProviderError):
    """Specifically broker-side: order rejected, insufficient funds, etc."""


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------


class MarketDataProvider(ABC):
    """Read-only price/volume access. Implementations should be safe to call
    from a scheduler thread; long-running sessions / sockets belong inside
    the adapter, not here.
    """

    name: str = "abstract"

    @abstractmethod
    def get_bars(
        self,
        symbol: Symbol,
        start: datetime,
        end: datetime,
        timeframe: Timeframe = Timeframe.D1,
    ) -> list[Bar]:
        """Return bars in chronological order. May be empty. Should NOT
        raise on "no data for this window" — return ``[]`` instead.
        """

    @abstractmethod
    def get_quote(self, symbol: Symbol) -> Quote:
        """Return the most recent available quote. Free providers may
        return a delayed quote; that's acceptable for M1.
        """

    def get_quotes(self, symbols: Iterable[Symbol]) -> dict[str, Quote]:
        """Default implementation calls ``get_quote`` per symbol. Adapters
        with batch endpoints should override for efficiency.
        """
        out: dict[str, Quote] = {}
        for s in symbols:
            try:
                out[s.key] = self.get_quote(s)
            except ProviderError:
                continue
        return out

    def close(self) -> None:  # pragma: no cover - default no-op
        """Release any persistent resources. Optional."""


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------


class NewsProvider(ABC):
    """Headline / article retrieval. Returns ``NewsItem`` records."""

    name: str = "abstract"

    @abstractmethod
    def search(
        self,
        query: str,
        since: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[NewsItem]:
        """Free-text search. ``since`` filters by publication time."""

    @abstractmethod
    def feed(
        self,
        symbols: Iterable[Symbol],
        since: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[NewsItem]:
        """Per-ticker news feed. The default implementation in concrete
        adapters typically dispatches to ``search`` with a ticker query;
        override only when the provider has a real per-ticker endpoint.
        """

    def close(self) -> None:  # pragma: no cover - default no-op
        ...


# ---------------------------------------------------------------------------
# Broker
# ---------------------------------------------------------------------------


class Broker(ABC):
    """Order management + account read access.

    Methods MUST be idempotent on ``client_id`` — submitting the same order
    twice with the same ``client_id`` should not produce two fills. This
    matters because a flaky scheduler retrying a tick is the rule, not the
    exception.
    """

    name: str = "abstract"

    @abstractmethod
    def submit_order(self, order: Order) -> Order:
        """Submit an order. Returns the same Order with broker-side fields
        populated (``broker_order_id``, ``status``, possibly
        ``avg_fill_price`` if the broker fills synchronously).
        """

    @abstractmethod
    def cancel_order(self, broker_order_id: str) -> bool:
        """Best-effort cancel. Returns True if the broker accepted the
        cancel; the order may still fill before the cancel takes effect.
        """

    @abstractmethod
    def list_positions(self) -> list[Position]:
        ...

    @abstractmethod
    def list_recent_fills(self, since: Optional[datetime] = None) -> list[Fill]:
        ...

    @abstractmethod
    def account_snapshot(self) -> AccountSnapshot:
        """Cash + total equity now. Used for mark-to-market journaling."""

    def close(self) -> None:  # pragma: no cover - default no-op
        ...
