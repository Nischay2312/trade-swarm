"""yfinance market-data adapter.

yfinance is unofficial and rate-limited but free, no API key, and supports
US + Canadian listings out of the box (Toronto = ``".TO"`` suffix, TSX
Venture = ``".V"``). It's the right starting point for M1.

Limitations to be aware of (and documented for future-you):

* Quotes are typically delayed 15 minutes for equities.
* Intraday history is bounded — yfinance only returns ~60 days of 1m
  bars and ~730 days of hourly bars; daily bars go back many years.
* The library can throw on transient HTTP errors; we wrap with a single
  retry and then surface ``ProviderError``.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Iterable, Optional

try:
    import yfinance as yf  # type: ignore[import-untyped]
except Exception as e:  # pragma: no cover - import-time path
    raise RuntimeError(
        "yfinance is not installed. `pip install -r requirements.txt` first."
    ) from e

from swarm.core import Bar, Quote, Symbol, Timeframe
from swarm.providers.base import MarketDataProvider, ProviderError


# yfinance interval strings — keep this map in one place so the rest of the
# code only ever speaks in our own ``Timeframe`` enum.
_YF_INTERVAL: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.H1: "60m",
    Timeframe.D1: "1d",
    Timeframe.W1: "1wk",
}


def _to_utc(ts) -> datetime:
    """yfinance returns tz-aware pandas Timestamps for intraday and naive
    ones for daily. Normalize to aware UTC datetimes either way.
    """
    py = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
    if py.tzinfo is None:
        return py.replace(tzinfo=timezone.utc)
    return py.astimezone(timezone.utc)


class YFinanceMarketData(MarketDataProvider):
    name = "yfinance"

    def __init__(self, retries: int = 1, retry_delay_sec: float = 1.5) -> None:
        self._retries = retries
        self._retry_delay = retry_delay_sec

    # -- bars ---------------------------------------------------------------

    def get_bars(
        self,
        symbol: Symbol,
        start: datetime,
        end: datetime,
        timeframe: Timeframe = Timeframe.D1,
    ) -> list[Bar]:
        interval = _YF_INTERVAL.get(timeframe)
        if interval is None:
            raise ProviderError(
                f"yfinance does not support timeframe {timeframe.value!r}"
            )

        last_err: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                df = yf.download(
                    tickers=symbol.ticker,
                    start=start,
                    end=end,
                    interval=interval,
                    auto_adjust=False,
                    progress=False,
                    threads=False,
                )
                break
            except Exception as e:  # noqa: BLE001 - yfinance throws plain Exception
                last_err = e
                if attempt < self._retries:
                    time.sleep(self._retry_delay)
                else:
                    raise ProviderError(
                        f"yfinance.download({symbol.ticker}) failed: {e}"
                    ) from e
        else:  # pragma: no cover - loop always breaks or raises above
            raise ProviderError(str(last_err))

        if df is None or df.empty:
            return []

        # Some symbols come back with a multi-index (e.g. when downloading
        # several at once). Single-symbol downloads should be flat — flatten
        # defensively in case yfinance changes behavior.
        if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
            df = df.droplevel(1, axis=1)

        out: list[Bar] = []
        for ts, row in df.iterrows():
            try:
                out.append(
                    Bar(
                        symbol=symbol,
                        ts=_to_utc(ts),
                        open=float(row["Open"]),
                        high=float(row["High"]),
                        low=float(row["Low"]),
                        close=float(row["Close"]),
                        volume=float(row.get("Volume", 0) or 0),
                        timeframe=timeframe,
                    )
                )
            except (KeyError, TypeError, ValueError):
                # Skip malformed rows rather than abort the whole window.
                continue
        return out

    # -- quotes -------------------------------------------------------------

    def get_quote(self, symbol: Symbol) -> Quote:
        last_err: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                ticker = yf.Ticker(symbol.ticker)
                # ``fast_info`` is the cheap path; falls back to ``info`` if
                # fast_info doesn't expose last_price for this symbol.
                fast = getattr(ticker, "fast_info", None)
                last_price: Optional[float] = None
                if fast is not None:
                    last_price = (
                        fast.get("last_price")
                        if isinstance(fast, dict)
                        else getattr(fast, "last_price", None)
                    )
                if last_price is None:
                    info = ticker.info or {}
                    last_price = info.get("regularMarketPrice") or info.get(
                        "currentPrice"
                    )
                if last_price is None:
                    raise ProviderError(
                        f"No last price available for {symbol.ticker} via yfinance"
                    )
                return Quote(
                    symbol=symbol,
                    ts=datetime.now(timezone.utc),
                    last=float(last_price),
                )
            except ProviderError:
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < self._retries:
                    time.sleep(self._retry_delay)
                    continue
                raise ProviderError(
                    f"yfinance quote({symbol.ticker}) failed: {e}"
                ) from e

        raise ProviderError(str(last_err))  # pragma: no cover

    # -- batch quote override ----------------------------------------------

    def get_quotes(self, symbols: Iterable[Symbol]) -> dict[str, Quote]:
        # yfinance supports multi-ticker downloads but its quote-style
        # endpoints don't batch cleanly across exchanges. Per-symbol calls
        # are fine for the M1 watchlist size; revisit if the watchlist
        # grows past ~50.
        return super().get_quotes(symbols)
