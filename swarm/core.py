"""Core domain types for trading-swarm.

These dataclasses are the lingua franca between providers, storage, agents,
and the CLI. Provider adapters convert their native shapes into / out of
these. Keeping the surface small here is deliberate — every new field shows
up as a column in SQLite and a knob in agent prompts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional


# ---------------------------------------------------------------------------
# Enumerations — using str-Enum so they round-trip cleanly through TOML/JSON.
# ---------------------------------------------------------------------------


class AssetClass(str, Enum):
    EQUITY = "equity"
    ETF = "etf"
    CRYPTO = "crypto"
    FX = "fx"
    FUTURE = "future"
    OPTION = "option"


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(str, Enum):
    PENDING = "pending"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class Timeframe(str, Enum):
    """Bar timeframes. Providers may not support all of these — they should
    raise ``NotImplementedError`` for unsupported values rather than silently
    return a different timeframe.
    """

    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    D1 = "1d"
    W1 = "1wk"


# ---------------------------------------------------------------------------
# Symbols
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Symbol:
    """An instrument identifier the whole system can pass around.

    ``ticker`` is the provider-facing string (e.g. ``"AAPL"``, ``"SHOP.TO"``,
    ``"BTC-USD"``). ``exchange`` is informational. ``asset_class`` drives
    scheduling/market-hours decisions later. ``currency`` is the quote
    currency, kept here so cross-currency portfolios are unambiguous.
    """

    ticker: str
    exchange: str = ""
    asset_class: AssetClass = AssetClass.EQUITY
    currency: str = "USD"

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.ticker

    @property
    def key(self) -> str:
        """Stable string key for use in SQLite, dict lookups, etc."""
        return f"{self.ticker}@{self.exchange or '-'}"


# ---------------------------------------------------------------------------
# Market data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Bar:
    """One OHLCV bar. ``ts`` is the bar's open time in UTC."""

    symbol: Symbol
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    timeframe: Timeframe = Timeframe.D1


@dataclass(frozen=True)
class Quote:
    """A point-in-time quote. ``last`` is required; bid/ask optional because
    not every free provider exposes them.
    """

    symbol: Symbol
    ts: datetime
    last: float
    bid: Optional[float] = None
    ask: Optional[float] = None
    volume: Optional[float] = None


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewsItem:
    """A single news/article record. Tickers is a list because one article
    often references several names. ``source`` should be a stable
    machine-readable string (``"yfinance"``, ``"marketaux"``…), not a human
    publisher name.
    """

    id: str  # provider-stable id; we'll fall back to sha1(url+ts) if missing
    ts: datetime
    title: str
    url: str
    source: str
    summary: str = ""
    tickers: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Orders / fills / positions
# ---------------------------------------------------------------------------


@dataclass
class Order:
    symbol: Symbol
    side: Side
    qty: float
    type: OrderType = OrderType.MARKET
    limit_price: Optional[float] = None
    client_id: Optional[str] = None  # caller-provided idempotency key
    status: OrderStatus = OrderStatus.PENDING
    submitted_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    filled_at: Optional[datetime] = None
    avg_fill_price: Optional[float] = None
    broker_order_id: Optional[str] = None  # populated by the broker adapter

    def is_terminal(self) -> bool:
        return self.status in {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
        }


@dataclass
class Fill:
    """A single execution against an order. Multi-fill orders aggregate via
    the broker adapter into ``Order.avg_fill_price`` plus N ``Fill`` rows.
    """

    order_client_id: str
    symbol: Symbol
    side: Side
    qty: float
    price: float
    ts: datetime
    fee: float = 0.0


@dataclass
class Position:
    symbol: Symbol
    qty: float
    avg_price: float

    def market_value(self, last: float) -> float:
        return self.qty * last

    def unrealized_pnl(self, last: float) -> float:
        return (last - self.avg_price) * self.qty


@dataclass
class AccountSnapshot:
    """Periodic snapshot used for mark-to-market + the performance dashboard."""

    ts: datetime
    cash: float
    equity: float  # cash + sum(market_value(positions))
    currency: str = "USD"


# ---------------------------------------------------------------------------
# Money helpers — kept tiny on purpose. We use floats end-to-end for now;
# Decimal can be introduced via a single conversion point if/when real money
# arrives in a later milestone.
# ---------------------------------------------------------------------------


def to_float(x: float | int | Decimal | str) -> float:
    """Lenient float coercion for values coming back from provider SDKs."""
    return float(Decimal(str(x))) if not isinstance(x, float) else x
