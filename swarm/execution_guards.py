"""Pre-trade checks for Alpaca (session clock, cash buying power, PDT-shaped exits).

Only ``alpaca`` / ``alpaca_paper`` brokers participate; local ``paper`` is a no-op.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[misc, assignment]

from swarm.config import Config
from swarm.core import to_float
from swarm.providers.base import Broker

log = logging.getLogger("swarm.execution")


_NY_TZ_NAME = "America/New_York"


@dataclass(frozen=True)
class AlpacaTradingState:
    is_open: bool
    buying_power: float
    cash: float
    daytrade_count: int


def _ny_today_utc(now: Optional[datetime] = None) -> date:
    if ZoneInfo is None:
        raise RuntimeError("zoneinfo unavailable; use Python 3.9+")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ZoneInfo(_NY_TZ_NAME)).date()


def _parse_opened_at(val: Any) -> Optional[datetime]:
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    s = str(val).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        s_norm = s.replace(" ", "T", 1) if "T" not in s and " " in s else s
        dt = datetime.fromisoformat(s_norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def load_alpaca_trading_state(broker: Broker) -> Optional[AlpacaTradingState]:
    """Return None when the broker is not Alpaca (skip guards)."""
    from swarm.providers.alpaca_broker import AlpacaBroker

    if not isinstance(broker, AlpacaBroker):
        return None
    clock = broker.read_trading_clock()
    acct = broker.read_account_row()
    is_open = bool(clock.get("is_open"))
    bp = to_float(acct.get("buying_power") or 0)
    cash = to_float(acct.get("cash") or 0)
    try:
        dtc = int(float(acct.get("daytrade_count") or 0))
    except (TypeError, ValueError):
        dtc = 0
    return AlpacaTradingState(
        is_open=is_open,
        buying_power=bp,
        cash=cash,
        daytrade_count=dtc,
    )


def _norm_mode(cfg: Config) -> str:
    m = (cfg.execution.mode or "standard").strip().lower()
    if m not in ("standard", "cash", "pdt_safe"):
        return "standard"
    return m


def execution_block_reason(
    cfg: Config,
    broker: Broker,
    *,
    op: str,
    est_notional_usd: Optional[float] = None,
    trade_row: Optional[dict] = None,
) -> Optional[str]:
    """Return a human-readable block reason, or ``None`` when the order may proceed.

    ``op`` is one of: ``open_buy``, ``open_sell``, ``close``.
    """
    mode = _norm_mode(cfg)
    if mode == "standard":
        return None

    try:
        st = load_alpaca_trading_state(broker)
    except Exception as e:
        msg = f"preflight failed ({e})"
        if cfg.execution.strict_preflight:
            log.warning("execution: blocking %s — %s", op, msg)
            return msg
        log.warning("execution: preflight error (non-strict) — %s", msg)
        return None

    if st is None:
        return None

    if not st.is_open:
        return "market closed (Alpaca clock)"

    if (
        mode == "pdt_safe"
        and op in ("open_buy", "open_sell")
        and st.daytrade_count >= int(cfg.execution.pdt_skip_opens_at_daytrade_count)
    ):
        return (
            f"pdt_safe: daytrade_count={st.daytrade_count} "
            f">= {cfg.execution.pdt_skip_opens_at_daytrade_count} (skipping new open)"
        )

    if (
        op == "close"
        and cfg.execution.block_same_day_close
        and trade_row
        and mode in ("cash", "pdt_safe")
    ):
        opened = _parse_opened_at(trade_row.get("opened_at"))
        if opened is not None:
            if ZoneInfo is None:
                pass
            else:
                o_day = opened.astimezone(ZoneInfo(_NY_TZ_NAME)).date()
                if o_day == _ny_today_utc():
                    return "same NYSE-calendar-day close blocked (cash / pdt_safe policy)"

    if op == "open_buy" and est_notional_usd is not None and est_notional_usd > 0:
        if est_notional_usd > float(st.buying_power) + 1e-6:
            return (
                f"buy notional {est_notional_usd:.2f} exceeds "
                f"buying_power {float(st.buying_power):.2f}"
            )

    return None
