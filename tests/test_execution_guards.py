"""Execution preflight helpers (Alpaca clock, buying power, policy blocks)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from swarm.config import Config, ExecutionConfig
from swarm.execution_guards import AlpacaTradingState, execution_block_reason


def test_standard_mode_no_op() -> None:
    cfg = Config(execution=ExecutionConfig(mode="standard"))
    broker = MagicMock()
    assert execution_block_reason(cfg, broker, op="open_buy", est_notional_usd=1e6) is None


def test_cash_blocks_when_market_closed() -> None:
    cfg = Config(execution=ExecutionConfig(mode="cash"))
    broker = MagicMock()
    st = AlpacaTradingState(
        is_open=False,
        buying_power=25_000.0,
        cash=10_000.0,
        daytrade_count=0,
    )
    with patch(
        "swarm.execution_guards.load_alpaca_trading_state",
        return_value=st,
    ):
        r = execution_block_reason(cfg, broker, op="open_buy", est_notional_usd=100.0)
    assert r is not None
    assert "closed" in r.lower()


def test_cash_blocks_over_buying_power() -> None:
    cfg = Config(execution=ExecutionConfig(mode="cash"))
    broker = MagicMock()
    st = AlpacaTradingState(
        is_open=True,
        buying_power=100.0,
        cash=100.0,
        daytrade_count=0,
    )
    with patch(
        "swarm.execution_guards.load_alpaca_trading_state",
        return_value=st,
    ):
        r = execution_block_reason(cfg, broker, op="open_buy", est_notional_usd=500.0)
    assert r is not None
    assert "buying_power" in r


def test_same_day_close_blocked_cash() -> None:
    cfg = Config(execution=ExecutionConfig(mode="cash", block_same_day_close=True))
    broker = MagicMock()
    st = AlpacaTradingState(
        is_open=True,
        buying_power=10_000.0,
        cash=10_000.0,
        daytrade_count=0,
    )
    now = datetime.now(timezone.utc)
    trade_row = {"opened_at": now.isoformat()}
    with patch(
        "swarm.execution_guards.load_alpaca_trading_state",
        return_value=st,
    ):
        r = execution_block_reason(cfg, broker, op="close", trade_row=trade_row)
    assert r is not None
    assert "same" in r.lower() or "calendar" in r.lower()
