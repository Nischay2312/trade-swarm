from __future__ import annotations

from swarm.portfolio import (
    corr,
    pct_returns_from_closes,
    realized_vol_pct,
    should_pause_opens,
    vol_target_qty,
)


def test_returns_and_vol() -> None:
    closes = [110.0, 100.0, 90.0, 100.0, 100.0]  # DESC (latest first)
    rets = pct_returns_from_closes(closes, lookback=10)
    assert len(rets) >= 3
    v = realized_vol_pct(rets)
    assert v is not None and v >= 0


def test_corr_basic() -> None:
    a = [0.01, 0.02, -0.01, 0.00, 0.03, -0.02]
    b = [0.01, 0.02, -0.01, 0.00, 0.03, -0.02]
    c = corr(a, b)
    assert c is not None and c > 0.99


def test_drawdown_pause() -> None:
    assert should_pause_opens(drawdown_pct=-12.0, pause_below_pct=-12.0) is True
    assert should_pause_opens(drawdown_pct=-11.9, pause_below_pct=-12.0) is False


def test_vol_target_qty_scales() -> None:
    base = vol_target_qty(
        equity=100_000,
        price=100,
        max_position_pct=0.10,
        vol_lookback_pct=None,
        target_vol_pct=2.0,
    )
    scaled_down = vol_target_qty(
        equity=100_000,
        price=100,
        max_position_pct=0.10,
        vol_lookback_pct=4.0,
        target_vol_pct=2.0,
    )
    assert scaled_down < base

