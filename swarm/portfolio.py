"""Deterministic portfolio overlays (fund-management style guardrails).

This module is intentionally pure/low-dependency so it is easy to unit test.
It does not place trades. It computes sizing caps and filters.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from typing import Optional


def pct_returns_from_closes(closes_desc: list[float], *, lookback: int = 21) -> list[float]:
    """Compute close-to-close returns from closes in DESC order (latest first)."""
    closes = [float(x) for x in closes_desc if isinstance(x, (int, float)) and x > 0]
    if len(closes) < 3:
        return []
    n = min(len(closes) - 1, lookback)
    out: list[float] = []
    for i in range(n):
        prev = closes[i + 1]
        cur = closes[i]
        if prev:
            out.append(cur / prev - 1.0)
    return out


def realized_vol_pct(rets: list[float]) -> Optional[float]:
    """Sample stdev of returns, expressed in percent (not annualized)."""
    if len(rets) < 2:
        return None
    mu = sum(rets) / len(rets)
    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
    return sqrt(var) * 100.0


def corr(a: list[float], b: list[float]) -> Optional[float]:
    """Pearson correlation for two equal-length return series."""
    n = min(len(a), len(b))
    if n < 5:
        return None
    x = a[:n]
    y = b[:n]
    mx = sum(x) / n
    my = sum(y) / n
    sx = sqrt(sum((v - mx) ** 2 for v in x))
    sy = sqrt(sum((v - my) ** 2 for v in y))
    if sx == 0 or sy == 0:
        return None
    cov = sum((x[i] - mx) * (y[i] - my) for i in range(n))
    return cov / (sx * sy)


def should_pause_opens(*, drawdown_pct: float, pause_below_pct: float) -> bool:
    """True if drawdown is at/under the pause threshold (negative pct)."""
    try:
        dd = float(drawdown_pct)
        thr = float(pause_below_pct)
    except Exception:
        return False
    return dd <= thr


def vol_target_qty(
    *,
    equity: float,
    price: float,
    max_position_pct: float,
    vol_lookback_pct: Optional[float],
    target_vol_pct: Optional[float],
) -> float:
    """Risk-based qty: base size * (target_vol / realized_vol)."""
    if equity <= 0 or price <= 0 or max_position_pct <= 0:
        return 0.0
    base_qty = (equity * max_position_pct) / price
    if not vol_lookback_pct or not target_vol_pct or vol_lookback_pct <= 0:
        return float(base_qty)
    scaler = max(0.1, min(3.0, float(target_vol_pct) / float(vol_lookback_pct)))
    return float(base_qty * scaler)


@dataclass(frozen=True)
class SectorExposure:
    sector: str
    notional: float

