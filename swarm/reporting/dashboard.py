"""Static HTML dashboard from journal SQL views."""

from __future__ import annotations

from html import escape
from pathlib import Path

from swarm.config import Config
from swarm.storage import Journal


def _table_html(title: str, headers: list[str], rows: list[list[str]]) -> str:
    th = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = ""
    for r in rows:
        body += "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in r) + "</tr>"
    if not rows:
        body = f'<tr><td colspan="{len(headers)}"><em>No rows</em></td></tr>'
    return f"<h2>{escape(title)}</h2><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"


def write_performance_html(*, cfg: Config, journal: Journal, path: Path) -> None:
    """Write a self-contained HTML file with win-rate, trades, costs."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    horizon = journal.query(
        "SELECT horizon, trades, wins, losses, avg_pnl, avg_pnl_pct "
        "FROM v_winrate_by_horizon ORDER BY horizon"
    )
    h_rows = [
        [
            str(r.get("horizon", "")),
            str(r.get("trades", "")),
            str(r.get("wins", "")),
            str(r.get("losses", "")),
            str(r.get("avg_pnl", "")),
            str(r.get("avg_pnl_pct", "")),
        ]
        for r in horizon
    ]

    trades = journal.query(
        "SELECT id, ticker, side, qty, avg_open_price, avg_close_price, "
        "realized_pnl, realized_pnl_pct, opened_at, closed_at, closed_reason "
        "FROM trades ORDER BY COALESCE(closed_at, opened_at) DESC LIMIT 80"
    )
    t_headers = [
        "id",
        "ticker",
        "side",
        "qty",
        "open",
        "close",
        "pnl",
        "pnl%",
        "opened",
        "closed",
        "reason",
    ]
    t_rows = [
        [
            str(r.get("id", "")),
            str(r.get("ticker", "")),
            str(r.get("side", "")),
            str(r.get("qty", "")),
            str(r.get("avg_open_price", "")),
            str(r.get("avg_close_price", "")),
            str(r.get("realized_pnl", "")),
            str(r.get("realized_pnl_pct", "")),
            str(r.get("opened_at", ""))[:19],
            (str(r.get("closed_at", ""))[:19] if r.get("closed_at") else ""),
            str(r.get("closed_reason", "")),
        ]
        for r in trades
    ]

    daily = journal.query(
        "SELECT day, calls, tokens_in, tokens_out, cost_usd "
        "FROM v_cost_daily ORDER BY day DESC LIMIT 21"
    )
    d_rows = [
        [
            str(r.get("day", "")),
            str(r.get("calls", "")),
            str(r.get("tokens_in", "")),
            str(r.get("tokens_out", "")),
            str(r.get("cost_usd", "")),
        ]
        for r in daily
    ]

    dd = journal.query(
        "SELECT ts, equity, peak, drawdown_pct FROM v_recent_drawdown ORDER BY ts DESC LIMIT 240"
    )
    dd_rows = [
        [
            str(r.get("ts", ""))[:19],
            str(r.get("equity", "")),
            str(r.get("peak", "")),
            str(r.get("drawdown_pct", "")),
        ]
        for r in dd
    ]

    cfg_src = escape(str(cfg.source_path or "config.toml"))
    body = "".join(
        [
            "<h1>trading-swarm performance</h1>",
            f"<p>Generated from journal · config: <code>{cfg_src}</code></p>",
            _table_html(
                "Win rate by horizon",
                ["horizon", "trades", "wins", "losses", "avg_pnl", "avg_pnl%"],
                h_rows,
            ),
            _table_html(
                "Recent trades",
                t_headers,
                t_rows,
            ),
            _table_html(
                "Token cost (recent days)",
                ["day", "agent_calls", "tokens_in", "tokens_out", "cost_usd"],
                d_rows,
            ),
            _table_html(
                "Drawdown (snapshot trail)",
                ["ts", "equity", "peak", "drawdown_pct"],
                dd_rows,
            ),
        ]
    )

    html = (
        "<!DOCTYPE html><html><head>"
        '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        "<title>trading-swarm dashboard</title>"
        "<style>body{font-family:system-ui,Segoe UI,sans-serif;margin:1.25rem;line-height:1.4}"
        "table{border-collapse:collapse;width:100%;margin-bottom:2rem;font-size:.9rem}"
        "th,td{border:1px solid #ccc;padding:.35rem .5rem;text-align:left}"
        "th{background:#f4f4f4}h1{font-size:1.4rem}</style></head>"
        f"<body>{body}</body></html>"
    )
    path.write_text(html, encoding="utf-8")
