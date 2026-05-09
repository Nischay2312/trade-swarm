"""Local in-memory paper broker.

Used while you don't yet have (or don't want to set up) Alpaca / IBKR. It
simulates a brokerage account against the latest available quote from a
``MarketDataProvider``. State is in-memory only; M1 wires this through the
SQLite journal in ``swarm.storage`` so restarts can rehydrate.

Behavior:

* Market orders fill at the current quote ``last`` price, immediately.
* Limit orders fill if the current ``last`` is at or better than the
  limit. They do NOT sit on the book — if the limit isn't immediately
  marketable, the order is rejected. (Realistic intraday queueing belongs
  in a later milestone or in the Alpaca/IBKR adapters that get it for
  free from the broker side.)
* Idempotency on ``order.client_id`` — re-submitting the same client id
  returns the previous order without a second fill.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from swarm.core import (
    AccountSnapshot,
    AssetClass,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    Symbol,
)
from swarm.providers.base import Broker, BrokerError, MarketDataProvider


class LocalPaperBroker(Broker):
    name = "paper"

    def __init__(
        self,
        *,
        starting_cash: float,
        currency: str,
        quote_provider: MarketDataProvider,
        journal_path: Optional[Path] = None,
    ) -> None:
        self._cash = float(starting_cash)
        self._currency = currency.upper()
        self._quotes = quote_provider

        self._positions: dict[str, Position] = {}  # keyed by Symbol.key
        self._orders_by_client: dict[str, Order] = {}
        self._orders_by_broker: dict[str, Order] = {}
        self._fills: list[Fill] = []
        self._lock = threading.Lock()
        self._journal_path = journal_path

        if journal_path is not None and Path(journal_path).exists():
            self._rehydrate_from_journal(Path(journal_path))

    # -- rehydration --------------------------------------------------------

    def _rehydrate_from_journal(self, path: Path) -> None:
        """Replay every recorded fill from the journal so positions and cash
        survive across process restarts. The journal is the source of truth;
        the in-memory broker state is just a cache.

        Replay is best-effort — individual rows that fail to apply (e.g. a
        sell exceeding the held quantity, possible if config changed) are
        skipped with no error so a corrupt fill never bricks the broker.
        """
        try:
            conn = sqlite3.connect(str(path))
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            return
        try:
            cur = conn.execute(
                "SELECT ticker, exchange, side, qty, price, ts "
                "FROM fills ORDER BY ts ASC, id ASC"
            )
            for r in cur.fetchall():
                try:
                    sym = Symbol(
                        ticker=r["ticker"],
                        exchange=r["exchange"] or "",
                        asset_class=AssetClass.EQUITY,
                        currency=self._currency,
                    )
                    side = Side(r["side"])
                    self._apply_fill(
                        sym, side, float(r["qty"]), float(r["price"])
                    )
                    self._fills.append(
                        Fill(
                            order_client_id="<rehydrated>",
                            symbol=sym,
                            side=side,
                            qty=float(r["qty"]),
                            price=float(r["price"]),
                            ts=datetime.fromisoformat(r["ts"]),
                        )
                    )
                except Exception:
                    continue
        except sqlite3.Error:
            return
        finally:
            conn.close()

    # -- helpers ------------------------------------------------------------

    def _last_price(self, symbol: Symbol) -> float:
        try:
            quote = self._quotes.get_quote(symbol)
        except Exception as e:  # noqa: BLE001
            raise BrokerError(
                f"Cannot price {symbol.ticker}: {e}"
            ) from e
        return float(quote.last)

    def _apply_fill(self, symbol: Symbol, side: Side, qty: float, price: float) -> None:
        existing = self._positions.get(symbol.key)
        if side is Side.BUY:
            cost = qty * price
            if cost > self._cash:
                raise BrokerError(
                    f"Insufficient cash: need {cost:.2f}, have {self._cash:.2f}"
                )
            self._cash -= cost
            if existing is None:
                self._positions[symbol.key] = Position(
                    symbol=symbol, qty=qty, avg_price=price
                )
            else:
                new_qty = existing.qty + qty
                new_avg = (
                    (existing.avg_price * existing.qty + price * qty) / new_qty
                    if new_qty != 0
                    else 0.0
                )
                self._positions[symbol.key] = Position(
                    symbol=symbol, qty=new_qty, avg_price=new_avg
                )
        else:  # SELL
            if existing is None or existing.qty < qty:
                # We don't support shorting in the paper broker for now.
                # Real shorting requires margin + locate, which is a real
                # broker concern.
                raise BrokerError(
                    f"Cannot sell {qty} {symbol.ticker} — current position "
                    f"{existing.qty if existing else 0}. Shorting is not "
                    "supported by the local paper broker."
                )
            self._cash += qty * price
            new_qty = existing.qty - qty
            if new_qty == 0:
                self._positions.pop(symbol.key, None)
            else:
                self._positions[symbol.key] = Position(
                    symbol=symbol, qty=new_qty, avg_price=existing.avg_price
                )

    # -- Broker API ---------------------------------------------------------

    def submit_order(self, order: Order) -> Order:
        client_id = order.client_id or str(uuid.uuid4())
        order.client_id = client_id

        with self._lock:
            prev = self._orders_by_client.get(client_id)
            if prev is not None:
                return prev

            ref_price = self._last_price(order.symbol)
            fill_price = ref_price

            if order.type is OrderType.LIMIT:
                if order.limit_price is None:
                    order.status = OrderStatus.REJECTED
                    self._orders_by_client[client_id] = order
                    raise BrokerError("Limit order missing limit_price")
                if order.side is Side.BUY and ref_price > order.limit_price:
                    order.status = OrderStatus.REJECTED
                    self._orders_by_client[client_id] = order
                    raise BrokerError(
                        f"BUY limit {order.limit_price} not marketable @ {ref_price}"
                    )
                if order.side is Side.SELL and ref_price < order.limit_price:
                    order.status = OrderStatus.REJECTED
                    self._orders_by_client[client_id] = order
                    raise BrokerError(
                        f"SELL limit {order.limit_price} not marketable @ {ref_price}"
                    )
                fill_price = order.limit_price

            self._apply_fill(order.symbol, order.side, order.qty, fill_price)

            now = datetime.now(timezone.utc)
            broker_id = f"paper-{uuid.uuid4().hex[:12]}"
            order.broker_order_id = broker_id
            order.status = OrderStatus.FILLED
            order.filled_at = now
            order.avg_fill_price = fill_price

            self._orders_by_client[client_id] = order
            self._orders_by_broker[broker_id] = order
            self._fills.append(
                Fill(
                    order_client_id=client_id,
                    symbol=order.symbol,
                    side=order.side,
                    qty=order.qty,
                    price=fill_price,
                    ts=now,
                )
            )
            return order

    def cancel_order(self, broker_order_id: str) -> bool:
        # Paper broker fills synchronously, so there's nothing to cancel.
        return False

    def list_positions(self) -> list[Position]:
        with self._lock:
            return list(self._positions.values())

    def list_recent_fills(self, since: Optional[datetime] = None) -> list[Fill]:
        with self._lock:
            if since is None:
                return list(self._fills)
            return [f for f in self._fills if f.ts >= since]

    def account_snapshot(self) -> AccountSnapshot:
        with self._lock:
            equity = self._cash
            for pos in self._positions.values():
                try:
                    last = self._last_price(pos.symbol)
                except BrokerError:
                    # If we can't price one symbol, skip it from MTM rather
                    # than failing the whole snapshot.
                    last = pos.avg_price
                equity += pos.market_value(last)

            return AccountSnapshot(
                ts=datetime.now(timezone.utc),
                cash=self._cash,
                equity=equity,
                currency=self._currency,
            )
