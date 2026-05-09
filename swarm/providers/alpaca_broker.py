"""Alpaca Trading API broker (paper or live) via REST.

Uses ``httpx`` — no ``alpaca-trade-api`` SDK. Reads credentials from env (names
configurable in ``config.toml``):

* ``ALPACA_API_KEY`` / ``ALPACA_API_SECRET`` (defaults)
* ``ALPACA_BASE_URL`` — e.g. ``https://paper-api.alpaca.markets`` for paper

Idempotency: re-using the same ``order.client_id`` returns the existing Alpaca
order (lookup by client order id) instead of submitting twice.
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote

import httpx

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
    to_float,
)
from swarm.providers.base import Broker, BrokerError


_ALPACA_SYM = re.compile(r"^[A-Z0-9.\-]+$")


def _alpaca_symbol(sym: Symbol) -> str:
    """Alpaca symbol string (US equities often match the watchlist ticker)."""
    return sym.ticker.upper().strip()


def _sanitize_client_order_id(raw: str, *, max_len: int = 120) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]", "-", raw.strip())[:max_len].strip("-")
    return s or uuid.uuid4().hex[:32]


_status_map = {
    "new": OrderStatus.PENDING,
    "accepted": OrderStatus.PENDING,
    "pending_new": OrderStatus.PENDING,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "cancelled": OrderStatus.CANCELLED,
    "rejected": OrderStatus.REJECTED,
    "expired": OrderStatus.CANCELLED,
    "partially_filled": OrderStatus.PENDING,
}


class AlpacaBroker(Broker):
    name = "alpaca"

    def __init__(
        self,
        *,
        api_key_env: str,
        api_secret_env: str,
        base_url_env: str,
        timeout_sec: float = 30.0,
    ) -> None:
        key = os.environ.get(api_key_env, "").strip()
        secret = os.environ.get(api_secret_env, "").strip()
        base = os.environ.get(base_url_env, "").strip().rstrip("/")
        if not key or not secret:
            raise BrokerError(
                f"AlpacaBroker requires {api_key_env!r} and {api_secret_env!r} in the environment."
            )
        if not base:
            raise BrokerError(
                f"AlpacaBroker requires {base_url_env!r} (e.g. https://paper-api.alpaca.markets)."
            )
        self._headers = {
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
        }
        self._trade_url = f"{base}/v2"
        self._client = httpx.Client(timeout=timeout_sec)
        # Alpaca activity feeds key fills by order uuid; journal expects client_id.
        self._fill_by_client: dict[str, Fill] = {}

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def _get(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        url = f"{self._trade_url}/{path.lstrip('/')}"
        r = self._client.get(url, headers=self._headers, params=params or {})
        return self._expect_json(r)

    def _post(self, path: str, body: dict) -> Any:
        url = f"{self._trade_url}/{path.lstrip('/')}"
        r = self._client.post(url, headers=self._headers, json=body)
        return self._expect_json(r)

    def _del(self, path: str) -> None:
        url = f"{self._trade_url}/{path.lstrip('/')}"
        r = self._client.delete(url, headers=self._headers)
        if r.status_code not in (200, 204):
            raise BrokerError(f"alpaca DELETE {path}: HTTP {r.status_code} {r.text[:200]}")

    @staticmethod
    def _expect_json(r: httpx.Response) -> Any:
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            try:
                payload = r.json()
                msg = payload.get("message", r.text)
            except Exception:
                msg = r.text[:500]
            raise BrokerError(f"alpaca HTTP {r.status_code}: {msg}")
        if not r.content.strip():
            return None
        try:
            return r.json()
        except ValueError as e:
            raise BrokerError(f"alpaca invalid JSON: {e}") from e

    def _get_order_by_client_id(self, client_order_id: str) -> Optional[dict]:
        enc = quote(client_order_id, safe="")
        data = self._get(f"orders:by_client_order/{enc}")
        return data if isinstance(data, dict) else None

    @staticmethod
    def _parse_time(s: Optional[str]) -> Optional[datetime]:
        if not s:
            return None
        try:
            # Alpaca returns RFC3339 with Z
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s)
        except ValueError:
            return None

    def _alpaca_order_to_order(self, row: dict, template: Order) -> Order:
        st = str(row.get("status") or "").lower()
        filled_qty = to_float(row.get("filled_qty") or 0)
        qty = to_float(row.get("qty") or template.qty)

        sym_raw = str(row.get("symbol") or template.symbol.ticker)
        sym = Symbol(ticker=sym_raw, exchange=template.symbol.exchange)

        out = Order(
            symbol=sym,
            side=Side(str(row.get("side") or template.side.value).lower()),
            qty=qty,
            type=template.type,
            limit_price=template.limit_price,
            client_id=str(row.get("client_order_id") or template.client_id),
            status=_status_map.get(st, OrderStatus.PENDING),
            broker_order_id=str(row.get("id") or ""),
        )
        fp = row.get("filled_avg_price")
        if fp is not None and str(fp).strip():
            out.avg_fill_price = to_float(fp)
        elif filled_qty and row.get("filled_avg_price"):
            out.avg_fill_price = to_float(row["filled_avg_price"])
        sub = self._parse_time(str(row.get("submitted_at") or ""))
        if sub:
            out.submitted_at = sub
        filled_at = self._parse_time(str(row.get("filled_at") or ""))
        if filled_at:
            out.filled_at = filled_at
        if st == "filled" or (filled_qty > 0 and abs(filled_qty - qty) < 1e-9):
            out.status = OrderStatus.FILLED
            if out.filled_at is None:
                out.filled_at = datetime.now(timezone.utc)
            if out.avg_fill_price is None and row.get("limit_price"):
                out.avg_fill_price = to_float(row["limit_price"])
        return out

    def submit_order(self, order: Order) -> Order:
        sym = _alpaca_symbol(order.symbol)
        if not _ALPACA_SYM.match(sym.replace(".", "")):
            raise BrokerError(f"Invalid Alpaca symbol derived from {order.symbol.ticker!r}")

        cid = _sanitize_client_order_id(order.client_id or uuid.uuid4().hex)
        order.client_id = cid

        existing = self._get_order_by_client_id(cid)
        if existing:
            return self._alpaca_order_to_order(existing, order)

        body: dict[str, Any] = {
            "symbol": sym,
            "qty": str(order.qty),
            "side": order.side.value,
            "type": order.type.value,
            "time_in_force": "day",
            "client_order_id": cid,
        }
        if order.type is OrderType.LIMIT:
            if order.limit_price is None:
                raise BrokerError("limit order missing limit_price")
            body["limit_price"] = str(order.limit_price)
        elif order.type is not OrderType.MARKET:
            raise BrokerError(f"Alpaca adapter only supports market/limit, not {order.type}")

        try:
            row = self._post("orders", body)
        except BrokerError as e:
            if "existing" in str(e).lower() or "422" in str(e):
                again = self._get_order_by_client_id(cid)
                if again:
                    return self._alpaca_order_to_order(again, order)
            raise

        if not isinstance(row, dict):
            raise BrokerError("alpaca: unexpected order response")

        submitted = datetime.now(timezone.utc)
        out = self._alpaca_order_to_order(row, order)
        if out.status is OrderStatus.PENDING and row.get("status") == "accepted":
            # Poll briefly — paper often fills market orders in the same response.
            oid = str(row.get("id") or "")
            if oid:
                try:
                    refreshed = self._get(f"orders/{oid}")
                    if isinstance(refreshed, dict):
                        out = self._alpaca_order_to_order(refreshed, order)
                except BrokerError:
                    pass
        if out.submitted_at == order.submitted_at and submitted:
            out.submitted_at = submitted

        if (
            out.status is OrderStatus.FILLED
            and out.avg_fill_price is not None
            and out.client_id
        ):
            self._fill_by_client[out.client_id] = Fill(
                order_client_id=out.client_id,
                symbol=out.symbol,
                side=out.side,
                qty=out.qty,
                price=float(out.avg_fill_price),
                ts=out.filled_at or datetime.now(timezone.utc),
                fee=0.0,
            )
        return out

    def cancel_order(self, broker_order_id: str) -> bool:
        if not broker_order_id:
            return False
        try:
            self._del(f"orders/{broker_order_id}")
            return True
        except BrokerError:
            return False

    def list_positions(self) -> list[Position]:
        data = self._get("positions")
        if not isinstance(data, list):
            return []
        out: list[Position] = []
        for row in data:
            try:
                sym = Symbol(
                    ticker=str(row.get("symbol") or ""),
                    exchange="",
                    asset_class=AssetClass.EQUITY,
                    currency="USD",
                )
                qty = to_float(row.get("qty") or 0)
                avg = to_float(row.get("avg_entry_price") or 0)
                if qty != 0:
                    out.append(Position(symbol=sym, qty=qty, avg_price=avg))
            except Exception:
                continue
        return out

    def list_recent_fills(self, since: Optional[datetime] = None) -> list[Fill]:
        cached = [
            f for f in self._fill_by_client.values()
            if since is None or f.ts >= since
        ]
        params: dict[str, Any] = {"activity_types": "FILL", "direction": "desc", "page_size": 100}
        if since is not None:
            params["after"] = since.isoformat().replace("+00:00", "Z")

        try:
            data = self._get("account/activities", params)
        except BrokerError:
            data = []

        if not isinstance(data, list):
            return sorted(cached, key=lambda f: f.ts, reverse=True)

        fills: list[Fill] = list(cached)
        for row in data:
            try:
                if str(row.get("activity_type") or "") != "FILL":
                    continue
                ts = self._parse_time(str(row.get("transaction_time") or ""))
                if ts is None:
                    continue
                if since is not None and ts < since:
                    continue
                sym = Symbol(
                    ticker=str(row.get("symbol") or ""),
                    exchange="",
                    asset_class=AssetClass.EQUITY,
                    currency="USD",
                )
                side = Side(str(row.get("side") or "buy").lower())
                qty = abs(to_float(row.get("qty") or 0))
                price = to_float(row.get("price") or 0)
                oid = str(row.get("order_id") or row.get("id") or "")
                fills.append(
                    Fill(
                        order_client_id=oid,
                        symbol=sym,
                        side=side,
                        qty=qty,
                        price=price,
                        ts=ts,
                        fee=0.0,
                    )
                )
            except Exception:
                continue
        fills.sort(key=lambda f: f.ts, reverse=True)
        return fills

    def account_snapshot(self) -> AccountSnapshot:
        row = self._get("account")
        if not isinstance(row, dict):
            raise BrokerError("alpaca: invalid account response")
        cash = to_float(row.get("cash") or 0)
        equity = to_float(row.get("equity") or cash)
        return AccountSnapshot(
            ts=datetime.now(timezone.utc),
            cash=cash,
            equity=equity,
            currency=str(row.get("currency") or "USD"),
        )

    def read_trading_clock(self) -> dict[str, Any]:
        """Alpaca ``GET /v2/clock`` — session open/close for the equities market."""
        data = self._get("clock")
        return data if isinstance(data, dict) else {}

    def read_account_row(self) -> dict[str, Any]:
        """Raw ``GET /v2/account`` row (buying power, daytrade_count, etc.)."""
        row = self._get("account")
        if not isinstance(row, dict):
            raise BrokerError("alpaca: invalid account response")
        return row
