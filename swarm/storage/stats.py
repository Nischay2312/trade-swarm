"""Read-only stats helpers, computed from the SQL views in ``schema.sql``.

Agents pull these into prompt context so "the system has memory" cashes
out as concrete numbers ("Past calls in this horizon: 3W / 9L; avg P&L
-1.2%"). Each helper returns plain dicts/lists so the caller can render
to a Rich table or stuff into a JSON payload without conversion.

Computing on demand from views — instead of materializing — keeps the
schema small and means changing a definition is just an edit to
``schema.sql``.
"""

from __future__ import annotations

from typing import Optional

from swarm.storage.journal import Journal


def winrate_by_horizon(journal: Journal) -> list[dict]:
    return journal.query("SELECT * FROM v_winrate_by_horizon ORDER BY horizon")


def winrate_by_ticker(journal: Journal, limit: int = 25) -> list[dict]:
    return journal.query(
        "SELECT * FROM v_winrate_by_ticker ORDER BY trades DESC LIMIT ?",
        (limit,),
    )


def recent_drawdown(journal: Journal, limit: int = 60) -> list[dict]:
    return journal.query(
        "SELECT * FROM v_recent_drawdown LIMIT ?", (limit,)
    )


def max_drawdown(journal: Journal) -> Optional[dict]:
    rows = journal.query(
        "SELECT MIN(drawdown_pct) AS min_drawdown_pct, "
        "       (SELECT ts FROM v_recent_drawdown ORDER BY drawdown_pct ASC LIMIT 1) AS at_ts "
        "FROM v_recent_drawdown"
    )
    return rows[0] if rows else None


def agent_activity(journal: Journal) -> list[dict]:
    return journal.query("SELECT * FROM v_agent_activity ORDER BY role, backend")


def open_position_count(journal: Journal) -> int:
    rows = journal.query(
        "SELECT COUNT(*) AS n FROM trades WHERE closed_at IS NULL"
    )
    return int(rows[0]["n"]) if rows else 0


def signal_count_today(journal: Journal) -> int:
    rows = journal.query(
        "SELECT COUNT(*) AS n FROM signals "
        "WHERE substr(ts, 1, 10) = strftime('%Y-%m-%d', 'now')"
    )
    return int(rows[0]["n"]) if rows else 0


def summary(journal: Journal) -> dict:
    """One-shot dict for prompt context. Cheap; safe to call every tick."""
    snap = journal.latest_snapshot()
    md = max_drawdown(journal) or {}
    return {
        "latest_equity": snap.equity if snap else None,
        "latest_cash": snap.cash if snap else None,
        "currency": snap.currency if snap else None,
        "max_drawdown_pct": md.get("min_drawdown_pct"),
        "open_positions": open_position_count(journal),
        "signals_today": signal_count_today(journal),
        "winrate_by_horizon": winrate_by_horizon(journal),
    }
