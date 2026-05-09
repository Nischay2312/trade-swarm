"""CLI entry point: ``python -m swarm <command>`` or ``swarm <command>``.

Commands:

    swarm watchlist                  - show configured watchlist
    swarm fetch TICKER [--days N]    - fetch + cache bars
    swarm quote TICKER [TICKER...]   - print current quotes
    swarm paper-buy TICKER QTY       - market BUY to paper broker
    swarm paper-sell TICKER QTY      - market SELL to paper broker
    swarm show                       - cash + positions + last snapshot
    swarm doctor                     - resolved config + provider/backend names
    swarm signals                    - list recent signals from SQLite
    swarm discovery-preview          - print candidate tickers from discovery sources (dry run)
    swarm why TICKER                - show latest agent reasoning for a ticker (from SQLite)
    swarm pm-run                    - run one portfolio manager cycle (paper rotate)
    swarm tick TICKER [TICKER...]    - run one analysis pipeline (synchronous)
    swarm daemon                     - start the APScheduler daemon (blocking)
    swarm serve [--no-auto-paper]    - daemon + Discord bot together (unattended paper default)
    swarm agents                     - show agent activity stats
    swarm cost                       - token + cost breakdown by model / day
    swarm alert-test                 - send a Discord webhook smoke test
    swarm notify MESSAGE             - ping you via the Discord bot (needs channel id)
    swarm dashboard [--out PATH]      - HTML performance report from the journal
    swarm reset-journal --yes           - wipe local SQLite (signals/trades/cache)
    swarm reflect TRADE_ID           - run Reflector on a closed trade
    swarm discord                    - run the Discord slash-command bot
    swarm maintainer-bundle          - write maintainer diag bundle (feedback + log tail)
    swarm maintainer-run             - bundle + run [maintainer].repair_command
    swarm feedback "..."             - append maintainer instruction (same inbox as /feedback)
    swarm supervisor                 - run serve + periodic maintainer (+ optional restarts)
    swarm maintainer-request-restart  - write restart flag for supervisor
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# Force UTF-8 on stdout/stderr so LLM output (em dashes, smart quotes, math
# symbols) doesn't crash on Windows where the default codec is cp1252.
# Must run before ``rich.Console`` is constructed.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # pragma: no cover - best-effort
            pass

import typer
from rich.console import Console
from rich.json import JSON as RichJSON
from rich.panel import Panel
from rich.table import Table

from swarm import config as cfg_module
from swarm.alerts import send_test_alert
from swarm.alerts.discord import AlertError
from swarm.agents import build_bridge
from swarm.agents.bridge import BridgeError
from swarm.agents.orchestrator import analyze, run_agent
from swarm.core import Order, OrderType, Side, Symbol, Timeframe
from swarm.execution_guards import execution_block_reason
from swarm.providers import build_broker, build_market_data
from swarm.storage import Journal
from swarm.storage.embeddings import build_embedder
from swarm.storage.stats import agent_activity, max_drawdown, summary as stats_summary


app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="trading-swarm CLI",
)
console = Console()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_symbol(ticker: str, watchlist: list[Symbol]) -> Symbol:
    for s in watchlist:
        if s.ticker.lower() == ticker.lower():
            return s
    return Symbol(ticker=ticker.upper())


def _open_journal(cfg) -> Journal:
    db_path = cfg.app.data_dir / "swarm.db"
    return Journal(db_path)


# ---------------------------------------------------------------------------
# Existing data + paper commands
# ---------------------------------------------------------------------------


@app.command()
def watchlist() -> None:
    """Show the configured watchlist."""
    cfg = cfg_module.load()
    table = Table(title="watchlist")
    table.add_column("ticker")
    table.add_column("exchange")
    table.add_column("asset_class")
    table.add_column("currency")
    for s in cfg.watchlist:
        table.add_row(s.ticker, s.exchange, s.asset_class.value, s.currency)
    console.print(table)
    if cfg.source_path:
        console.print(f"[dim]config: {cfg.source_path}[/dim]")


@app.command()
def fetch(
    ticker: str = typer.Argument(..., help="Symbol, e.g. AAPL or SHOP.TO"),
    days: int = typer.Option(120, "--days", help="Lookback window in days"),
    timeframe: str = typer.Option("1d", "--timeframe", help="Bar timeframe"),
) -> None:
    """Fetch bars for one symbol and cache them in the journal."""
    cfg = cfg_module.load()
    sym = _resolve_symbol(ticker, cfg.watchlist)
    md = build_market_data(cfg)
    tf = Timeframe(timeframe)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)

    bars = md.get_bars(sym, start, end, tf)
    with _open_journal(cfg) as j:
        j.sync_watchlist(cfg.watchlist)
        n = j.upsert_bars(bars, provider=md.name)
    console.print(
        f"[green]fetched[/green] {len(bars)} bars for {sym.ticker} "
        f"({tf.value}) via {md.name}; cached {n} rows"
    )


@app.command()
def quote(
    tickers: list[str] = typer.Argument(..., help="One or more symbols"),
) -> None:
    """Print current quotes."""
    cfg = cfg_module.load()
    md = build_market_data(cfg)

    table = Table(title=f"quotes ({md.name})")
    table.add_column("ticker")
    table.add_column("last", justify="right")
    table.add_column("ts (UTC)")

    for t in tickers:
        sym = _resolve_symbol(t, cfg.watchlist)
        try:
            q = md.get_quote(sym)
            table.add_row(sym.ticker, f"{q.last:,.4f}", q.ts.isoformat())
        except Exception as e:  # noqa: BLE001 - surface to user
            table.add_row(sym.ticker, "-", f"[red]{e}[/red]")
    console.print(table)


def _paper_trade(side: Side, ticker: str, qty: float) -> None:
    cfg = cfg_module.load()
    sym = _resolve_symbol(ticker, cfg.watchlist)
    broker = build_broker(cfg)

    est: Optional[float] = None
    try:
        md = build_market_data(cfg)
        est = float(md.get_quote(sym).last or 0) * float(qty)
    except Exception:  # noqa: BLE001
        est = None
    op = "open_buy" if side == Side.BUY else "open_sell"
    br = execution_block_reason(cfg, broker, op=op, est_notional_usd=est, trade_row=None)
    if br:
        console.print(f"[yellow]order blocked (execution policy):[/yellow] {br}")
        raise typer.Exit(code=2)

    order = Order(symbol=sym, side=side, qty=qty, type=OrderType.MARKET)
    try:
        result = broker.submit_order(order)
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]order rejected:[/red] {e}")
        raise typer.Exit(code=2)

    with _open_journal(cfg) as j:
        j.record_order(result)
        for f in broker.list_recent_fills():
            if f.order_client_id == result.client_id:
                j.record_fill(f)
        j.record_snapshot(broker.account_snapshot())

    console.print(
        f"[green]{side.value.upper()} filled[/green] "
        f"{result.qty} {sym.ticker} @ {result.avg_fill_price:.4f}"
    )


@app.command("paper-buy")
def paper_buy(
    ticker: str = typer.Argument(...),
    qty: float = typer.Argument(..., help="Number of shares"),
) -> None:
    """Submit a paper-broker market BUY."""
    _paper_trade(Side.BUY, ticker, qty)


@app.command("paper-sell")
def paper_sell(
    ticker: str = typer.Argument(...),
    qty: float = typer.Argument(..., help="Number of shares"),
) -> None:
    """Submit a paper-broker market SELL."""
    _paper_trade(Side.SELL, ticker, qty)


@app.command("maintainer-bundle")
def maintainer_bundle() -> None:
    """Write ``data/maintainer/last_bundle.txt`` (recent / feedback + newest log tail)."""
    cfg = cfg_module.load()
    from swarm.maintainer import refresh_maintainer_bundle

    path, _ = refresh_maintainer_bundle(cfg)
    console.print(f"[green]bundle[/green] → {path}")


@app.command("maintainer-run")
def maintainer_run() -> None:
    """Build the maintainer bundle and run agent/repair per ``[maintainer]``."""
    cfg = cfg_module.load()
    from swarm.maintainer import run_maintainer_cycle

    summary = run_maintainer_cycle(cfg)
    console.print(RichJSON(json.dumps(summary, indent=2)))


@app.command("feedback")
def feedback_cmd(
    message: str = typer.Argument(..., help="Instruction or note for the maintainer inbox"),
) -> None:
    """Append one JSON line to ``data/feedback/inbox.jsonl`` (same source as Discord /feedback)."""
    cfg = cfg_module.load()
    from swarm.maintainer import append_feedback

    p = append_feedback(cfg, user_id=0, username="cli", message=message)
    console.print(f"[green]feedback[/green] → {p}")


@app.command("maintainer-request-restart")
def maintainer_request_restart(
    reason: str = typer.Argument("", help="Optional one-line reason"),
) -> None:
    """Write ``data/maintainer/restart_serve_requested.txt`` for ``swarm supervisor``."""
    cfg = cfg_module.load()
    from swarm.maintainer import request_serve_restart

    p = request_serve_restart(cfg, reason or "manual restart requested")
    console.print(f"[green]restart flag[/green] → {p}")


@app.command("supervisor")
def supervisor_cmd(
    maintainer_interval_minutes: float = typer.Option(
        20.0, "--maintainer-interval", "-m",
        help="Minutes between maintainer cycles (minimum 10s sleep enforced)",
    ),
    python_exe: Optional[str] = typer.Option(
        None, "--python",
        help="Interpreter for serve (default: current)",
    ),
    restart_after_maintainer: bool = typer.Option(
        False, "--restart-after-maintainer",
        help="Restart serve after every maintainer cycle",
    ),
    serve_extra: str = typer.Option(
        "", "--serve-extra",
        help='Extra args for serve (shlex), e.g. --no-auto-paper',
    ),
) -> None:
    """Run ``swarm serve`` as child process; periodically ``maintainer-run``. Restarts serve when a restart flag exists or ``--restart-after-maintainer``.

    Set **[maintainer].enabled = false** in config so ``serve`` does not also schedule maintainer."""
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
    )
    cfg = cfg_module.load()
    py = python_exe or sys.executable
    extra = shlex.split(serve_extra, posix=sys.platform != "win32") if serve_extra.strip() else []
    interval_sec = max(10.0, float(maintainer_interval_minutes) * 60.0)

    from swarm.supervisor import run_supervisor

    console.print(
        "[bold]supervisor[/bold]: python=%s interval=%.0fs restart_always=%s serve_extra=%s"
        % (py, interval_sec, restart_after_maintainer, extra or "(none)"),
    )
    run_supervisor(
        cfg,
        python_exe=py,
        serve_argv_extra=extra,
        maintainer_interval_sec=interval_sec,
        restart_after_every_maintainer=restart_after_maintainer,
    )


@app.command()
def show() -> None:
    """Show current paper account state."""
    cfg = cfg_module.load()
    broker = build_broker(cfg)
    snap = broker.account_snapshot()
    positions = broker.list_positions()

    console.print(
        f"[bold]paper account[/bold]  cash=[green]{snap.cash:,.2f}[/green] "
        f"equity=[green]{snap.equity:,.2f}[/green] {snap.currency}"
    )
    if not positions:
        console.print("[dim]no open positions[/dim]")
        return

    table = Table(title="positions")
    table.add_column("ticker")
    table.add_column("qty", justify="right")
    table.add_column("avg_price", justify="right")
    for p in positions:
        table.add_row(
            p.symbol.ticker, f"{p.qty:g}", f"{p.avg_price:,.4f}"
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


@app.command()
def signals(
    limit: int = typer.Option(15, "--limit", help="Max signals to show"),
    all_: bool = typer.Option(False, "--all", help="Include non-accepted signals"),
) -> None:
    """List recent signals from SQLite."""
    cfg = cfg_module.load()
    with _open_journal(cfg) as j:
        if all_:
            rows = j.query(
                "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis "
                "FROM signals ORDER BY ts DESC LIMIT ?",
                (int(limit),),
            )
        else:
            rows = j.query(
                "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis "
                "FROM signals WHERE accepted = 1 ORDER BY ts DESC LIMIT ?",
                (int(limit),),
            )

    if not rows:
        console.print("[dim]no signals yet[/dim]")
        return

    table = Table(title=f"signals (latest {len(rows)})")
    table.add_column("id", justify="right")
    table.add_column("ts")
    table.add_column("ticker")
    table.add_column("side")
    table.add_column("conf", justify="right")
    table.add_column("horizon")
    table.add_column("accepted", justify="right")
    table.add_column("thesis")
    for r in rows:
        table.add_row(
            str(r.get("id") or ""),
            str(r.get("ts") or "")[:19],
            str(r.get("ticker") or ""),
            str(r.get("side") or ""),
            f"{float(r.get('confidence') or 0.0):.2f}",
            str(r.get("horizon") or ""),
            "1" if int(r.get("accepted") or 0) else "0",
            (str(r.get("thesis") or "")[:80] + "…") if str(r.get("thesis") or "") else "",
        )
    console.print(table)


@app.command()
def watching(
    limit: int = typer.Option(25, "--limit", help="Max WATCH signals to show"),
) -> None:
    """List the latest accepted WATCH signals (the system is 'watching' these)."""
    cfg = cfg_module.load()
    with _open_journal(cfg) as j:
        rows = j.query(
            "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis "
            "FROM signals "
            "WHERE accepted = 1 AND lower(side) = 'watch' "
            "ORDER BY ts DESC LIMIT ?",
            (int(limit),),
        )
    if not rows:
        console.print("[dim]no accepted WATCH signals yet[/dim]")
        return

    table = Table(title=f"watching (accepted WATCH) (latest {len(rows)})")
    table.add_column("id", justify="right")
    table.add_column("ts")
    table.add_column("ticker")
    table.add_column("conf", justify="right")
    table.add_column("horizon")
    table.add_column("thesis")
    for r in rows:
        table.add_row(
            str(r.get("id") or ""),
            str(r.get("ts") or "")[:19],
            str(r.get("ticker") or ""),
            f"{float(r.get('confidence') or 0.0):.2f}",
            str(r.get("horizon") or ""),
            (str(r.get("thesis") or "")[:100] + "…") if str(r.get("thesis") or "") else "",
        )
    console.print(table)


@app.command("signal")
def signal_detail(
    signal_id: int = typer.Argument(..., help="signals.id to inspect"),
) -> None:
    """Show full stored JSON decision for one signal (scout/analyst/critic/risk)."""
    cfg = cfg_module.load()
    with _open_journal(cfg) as j:
        rows = j.query(
            "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis, payload_json "
            "FROM signals WHERE id = ?",
            (int(signal_id),),
        )
    if not rows:
        console.print(f"[red]no signal {signal_id}[/red]")
        raise typer.Exit(code=2)
    s = rows[0]
    title = (
        f"{s.get('ticker')} signal_id={s.get('id')} "
        f"side={s.get('side')} accepted={s.get('accepted')} conf={s.get('confidence')}"
    )
    console.print(Panel(RichJSON(s.get("payload_json") or "{}"), title=title))


@app.command()
def doctor() -> None:
    """Show resolved config + provider/backend names."""
    cfg = cfg_module.load()
    bridge = build_bridge(cfg)
    console.print(f"config:        {cfg.source_path}")
    console.print(f"data_dir:      {cfg.app.data_dir}")
    console.print(f"market_data:   {cfg.providers.market_data}")
    console.print(f"news:          {cfg.providers.news}")
    console.print(f"broker:        {cfg.providers.broker}")
    console.print(f"agents.backend (resolved): {bridge.name}")
    console.print(
        f"agents.model:  {cfg.agents.model}  "
        f"auto_open_paper={cfg.agents.auto_open_paper}"
    )
    console.print(f"embedding:     {cfg.agents.embedding_model} dim={cfg.agents.embedding_dim}")
    import os as _os
    console.print(
        f"alerts:       {cfg.alerts.provider} "
        f"enabled={cfg.alerts.enabled} "
        f"accepted_only={cfg.alerts.accepted_only} "
        f"webhook_env={cfg.alerts.discord_webhook_env}"
    )
    console.print(
        "discord_bot:  "
        f"token_env={cfg.alerts.discord_bot_token_env} "
        f"set={bool(_os.environ.get(cfg.alerts.discord_bot_token_env))} "
        f"guild_env={cfg.alerts.discord_bot_guild_id_env} "
        f"set={bool(_os.environ.get(cfg.alerts.discord_bot_guild_id_env))}"
    )
    notify_ch = _os.environ.get(cfg.alerts.discord_notify_channel_env, "").strip()
    console.print(
        "discord_ping: "
        f"notify_channel_env={cfg.alerts.discord_notify_channel_env} "
        f"set={bool(notify_ch)} "
        f"mention_env={cfg.alerts.discord_mention_user_id_env} "
        f"set={bool(_os.environ.get(cfg.alerts.discord_mention_user_id_env, '').strip())}"
    )
    console.print(
        "finnhub:      "
        f"key_env={cfg.providers.finnhub_api_key_env} "
        f"set={bool(_os.environ.get(cfg.providers.finnhub_api_key_env))}"
    )
    d = cfg.discovery
    console.print(
        "discovery:    "
        f"enabled={d.enabled} merge_limit={d.merge_limit} ttl_h={d.ttl_hours} "
        f"reddit={d.reddit_enabled} finnhub_general={d.finnhub_general}"
    )
    p = cfg.portfolio
    console.print(
        "portfolio:    "
        f"enabled={p.enabled} max_pos={p.max_positions} max_actions={p.max_actions_per_tick} "
        f"pos_cap={p.max_position_pct} target_vol_20d={p.target_vol_20d_pct} "
        f"corr_max={p.corr_max} dd_pause={p.pause_on_drawdown_pct}"
    )
    ex = cfg.execution
    console.print(
        "execution:    "
        f"mode={ex.mode} block_same_day_close={ex.block_same_day_close} "
        f"pdt_skip_opens_at_dtc={ex.pdt_skip_opens_at_daytrade_count} "
        f"strict_preflight={ex.strict_preflight}"
    )
    m = cfg.maintainer
    console.print(
        "maintainer:   "
        f"enabled={m.enabled} interval_m={m.interval_minutes} health_scan={m.health_scan_enabled} "
        f"cursor_cli={m.invoke_cursor_cli} notify={m.notify_discord}:{m.notify_when} "
        f"repair_cmd_set={bool(m.repair_command.strip())}"
    )
    console.print(f"watchlist:     {len(cfg.watchlist)} symbols")


@app.command("discovery-preview")
def discovery_preview(
    json_out: bool = typer.Option(
        False, "--json", help="Emit JSON list of [ticker, source_tag] pairs"
    ),
) -> None:
    """Dry-run the deterministic discovery harvest and print results.

    This does NOT call any LLM. It simply polls configured sources (Finnhub general
    related tickers, optional Reddit hot feeds, optional RSS URLs) and extracts
    ticker-like tokens into ``(ticker, source_tag)`` pairs.
    """
    cfg = cfg_module.load()
    if not cfg.discovery.enabled:
        console.print("[yellow]discovery is disabled[/yellow] (set [discovery].enabled=true)")
        raise typer.Exit(code=2)

    try:
        from swarm.discovery.ingest import harvest_discovery_pairs
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]discovery ingest unavailable:[/red] {e}")
        raise typer.Exit(code=2) from e

    try:
        pairs = harvest_discovery_pairs(cfg)
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]discovery harvest failed:[/red] {e}")
        raise typer.Exit(code=2) from e

    if json_out:
        print(json.dumps(pairs, indent=2))
        return

    if not pairs:
        console.print("[dim]no candidates found this pass[/dim]")
        return

    by_ticker: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for tic, tag in pairs:
        by_ticker[str(tic)][str(tag)] += 1

    table = Table(title=f"discovery preview ({len(pairs)} bumps, {len(by_ticker)} tickers)")
    table.add_column("ticker")
    table.add_column("bumps", justify="right")
    table.add_column("sources (tag=count)")

    # Deterministic-ish: highest bumps first, then ticker alpha.
    rows = sorted(
        by_ticker.items(),
        key=lambda kv: (-sum(kv[1].values()), kv[0]),
    )
    for tic, tags in rows[: max(1, cfg.discovery.merge_limit)]:
        bumps = sum(tags.values())
        src = ", ".join(f"{k}={v}" for k, v in sorted(tags.items()))
        table.add_row(tic, str(bumps), src)
    console.print(table)


@app.command()
def why(
    ticker: str = typer.Argument(..., help="Ticker, e.g. AAPL"),
    limit: int = typer.Option(12, "--limit", help="Max agent_run rows to show"),
) -> None:
    """Show the latest stored agent reasoning for a ticker.

    Reads from the SQLite audit trail (`agent_runs`). Useful for answering:
    'why did we skip this?' or 'why did we open this trade?'.
    """
    cfg = cfg_module.load()
    tic = ticker.strip().upper().lstrip("$")
    if not tic:
        raise typer.Exit(code=2)

    with _open_journal(cfg) as j:
        rows = j.query(
            "SELECT ts, role, status, signal_id, latency_ms, cost_usd, response_json, error_msg "
            "FROM agent_runs WHERE ticker = ? "
            "ORDER BY ts DESC LIMIT ?",
            (tic, int(limit)),
        )

    if not rows:
        console.print(f"[yellow]no agent_runs found for[/yellow] {tic}")
        return

    table = Table(title=f"why {tic} (latest {len(rows)})")
    for col in ("ts", "role", "status", "signal_id", "lat_ms", "cost_usd"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r.get("ts") or "")[:19],
            str(r.get("role") or ""),
            str(r.get("status") or ""),
            str(r.get("signal_id") or ""),
            str(r.get("latency_ms") or ""),
            f"{(r.get('cost_usd') or 0):.4f}",
        )
    console.print(table)

    # Print the most recent response payload (structured JSON) for quick inspection.
    latest = rows[0]
    if latest.get("response_json"):
        console.print(Panel(RichJSON(latest["response_json"]), title="latest response_json"))
    elif latest.get("error_msg"):
        console.print(Panel(str(latest["error_msg"]), title="latest error"))


@app.command("positions-why")
def positions_why() -> None:
    """Explain the current open positions (trade->signal->agent rationale)."""
    cfg = cfg_module.load()
    broker = build_broker(cfg)
    positions = broker.list_positions()
    if not positions:
        console.print("[dim]no open positions[/dim]")
        return

    with _open_journal(cfg) as j:
        open_trades = j.query(
            "SELECT id, signal_id, ticker, opened_at, avg_open_price, qty "
            "FROM trades WHERE closed_at IS NULL ORDER BY opened_at ASC"
        )
        by_ticker: dict[str, dict] = {str(r.get("ticker") or ""): r for r in open_trades}

        table = Table(title=f"open positions (explain) ({len(positions)})")
        table.add_column("ticker")
        table.add_column("qty", justify="right")
        table.add_column("avg_price", justify="right")
        table.add_column("trade_id", justify="right")
        table.add_column("signal_id", justify="right")
        table.add_column("opened_at")
        for p in positions:
            t = by_ticker.get(p.symbol.ticker) or {}
            table.add_row(
                p.symbol.ticker,
                f"{p.qty:g}",
                f"{p.avg_price:,.4f}",
                str(t.get("id") or ""),
                str(t.get("signal_id") or ""),
                str(t.get("opened_at") or "")[:19],
            )
        console.print(table)

        # Then print the stored decision payload for each trade (most useful part).
        for p in positions:
            t = by_ticker.get(p.symbol.ticker) or {}
            trade_id = t.get("id")
            signal_id = t.get("signal_id")
            if not signal_id:
                continue
            sig_rows = j.query(
                "SELECT ts, ticker, side, confidence, horizon, accepted, thesis, payload_json "
                "FROM signals WHERE id = ?",
                (int(signal_id),),
            )
            if not sig_rows:
                continue
            sig = sig_rows[0]
            title = (
                f"{sig.get('ticker')} trade_id={trade_id} signal_id={signal_id} "
                f"side={sig.get('side')} accepted={sig.get('accepted')} conf={sig.get('confidence')}"
            )
            console.print(Panel(RichJSON(sig.get("payload_json") or "{}"), title=title))


@app.command("pm-run")
def pm_run() -> None:
    """Run one daemon-style tick + portfolio-manager pass (one-shot)."""
    cfg = cfg_module.load()
    from swarm import daemon as daemon_mod

    if not cfg.portfolio.enabled:
        console.print(
            "[yellow]portfolio is disabled[/yellow] (set [portfolio].enabled=true)"
        )
        raise typer.Exit(code=2)
    daemon_mod.job_tick(cfg)


# ---------------------------------------------------------------------------
# Agent pipeline
# ---------------------------------------------------------------------------


@app.command()
def tick(
    tickers: list[str] = typer.Argument(
        None, help="Tickers to analyze; defaults to the watchlist"
    ),
    json_out: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON instead of tables"
    ),
) -> None:
    """Run one analysis pipeline tick for one or more symbols."""
    cfg = cfg_module.load()
    bridge = build_bridge(cfg)

    if not tickers:
        symbols = cfg.watchlist
        if not symbols:
            console.print("[red]no tickers and empty watchlist[/red]")
            raise typer.Exit(code=2)
    else:
        symbols = [_resolve_symbol(t, cfg.watchlist) for t in tickers]

    journal = _open_journal(cfg)
    md = build_market_data(cfg)
    broker = build_broker(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    try:
        for sym in symbols:
            try:
                result = analyze(
                    sym,
                    cfg=cfg,
                    journal=journal,
                    bridge=bridge,
                    broker=broker,
                    market=md,
                    embedder=embedder,
                )
            except BridgeError as e:
                console.print(f"[red]bridge error for {sym.ticker}:[/red] {e}")
                continue

            if json_out:
                print(json.dumps(result, default=str))
                continue

            _render_tick(sym, result)
    finally:
        journal.close()


def _render_tick(sym: Symbol, result: dict) -> None:
    if result.get("skipped"):
        console.print(
            Panel(
                f"[yellow]skipped[/yellow] — {result['skipped']}",
                title=sym.ticker,
            )
        )
        return

    analyst = result.get("analyst") or {}
    risk = result.get("risk") or {}
    critic = result.get("critic") or {}

    body = (
        f"[bold]{analyst.get('side', '?').upper()}[/bold] "
        f"conf={analyst.get('confidence', 0):.2f} "
        f"horizon={analyst.get('horizon', '?')}\n"
        f"{analyst.get('thesis', '')}\n\n"
        f"[bold]Bull[/bold]: {analyst.get('bull', '')}\n"
        f"[bold]Bear[/bold]: {analyst.get('bear', '')}\n\n"
        f"[bold]Critic delta[/bold] {critic.get('confidence_delta', 0):+.2f}\n"
        f"[bold]Risk[/bold] {'accepted' if risk.get('accepted') else 'blocked'} "
        f"-- {', '.join(risk.get('reasons', []))}\n\n"
        f"[dim]signal_id={result.get('signal_id')} trade_id={result.get('trade_id')}[/dim]"
    )
    console.print(Panel(body, title=sym.ticker))


@app.command()
def daemon() -> None:
    """Start the APScheduler daemon (blocking). Ctrl+C to stop."""
    from swarm import daemon as daemon_mod

    daemon_mod.run()


@app.command()
def serve(
    no_auto_paper: bool = typer.Option(
        False,
        "--no-auto-paper",
        help="Do not set SWARM_AUTO_OPEN_PAPER=1 for the daemon (use config/.env only).",
    ),
    skip_notify: bool = typer.Option(
        False,
        "--skip-notify",
        help="Do not post a Discord bot ping when workers start.",
    ),
) -> None:
    """Run the **scheduler daemon** and **Discord slash bot** in parallel.

    One process each: same journal, same ``.env``. The daemon child gets
    ``SWARM_AUTO_OPEN_PAPER=1`` by default so **Risk-accepted signals open paper
    positions without you** (override with ``--no-auto-paper`` or set
    ``SWARM_AUTO_OPEN_PAPER=0`` in the environment before launch).

    **Ctrl+C** stops both. For production, run under a supervisor that restarts
    this command on crash.
    """
    import os

    cfg = cfg_module.load()
    py = sys.executable
    cwd = os.getcwd()
    base_env = os.environ.copy()
    daemon_env = base_env.copy()
    if not no_auto_paper:
        daemon_env["SWARM_AUTO_OPEN_PAPER"] = "1"

    console.print(
        "[bold green]serve[/bold green]: launching [cyan]daemon[/cyan] + [cyan]discord[/cyan] "
        f"(auto_open_paper={'config+env' if no_auto_paper else 'forced on for daemon'})"
    )

    daemon_p = subprocess.Popen(
        [py, "-m", "swarm", "daemon"],
        env=daemon_env,
        cwd=cwd,
    )
    discord_p = subprocess.Popen(
        [py, "-m", "swarm", "discord"],
        env=base_env,
        cwd=cwd,
    )

    if not skip_notify:
        time.sleep(2.5)
        try:
            from swarm.alerts.discord_bot_notify import notify_via_discord_bot

            notify_via_discord_bot(
                cfg,
                "trading-swarm **serve** is up: daemon (paper auto-open ON unless you used "
                "--no-auto-paper) + Discord slash bot. Query with /status /signals /time /tick etc. "
                "Ctrl+C in the serve terminal stops both.",
                mention=True,
            )
            console.print("[dim]Discord notify sent (serve ready).[/dim]")
        except Exception as e:  # noqa: BLE001
            console.print(f"[yellow]serve notify skipped:[/yellow] {e}")

    rc = 0
    try:
        while True:
            dr, gr = daemon_p.poll(), discord_p.poll()
            if dr is not None:
                rc = dr or 0
                console.print(f"[yellow]daemon exited[/yellow] code={rc}")
                if gr is None:
                    discord_p.terminate()
                    try:
                        discord_p.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        discord_p.kill()
                break
            if gr is not None:
                rc = gr or 0
                console.print(f"[yellow]discord exited[/yellow] code={rc}")
                if dr is None:
                    daemon_p.terminate()
                    try:
                        daemon_p.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        daemon_p.kill()
                break
            time.sleep(0.4)
    except KeyboardInterrupt:
        console.print("[bold]shutdown:[/bold] stopping daemon + discord…")
        rc = 130
    finally:
        for p in (daemon_p, discord_p):
            if p.poll() is None:
                p.terminate()
        for p in (daemon_p, discord_p):
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
    raise typer.Exit(rc)


@app.command()
def agents() -> None:
    """Show agent activity stats from the audit trail."""
    cfg = cfg_module.load()
    with _open_journal(cfg) as j:
        rows = agent_activity(j)
        s = stats_summary(j)
        md = max_drawdown(j) or {}

    table = Table(title="agent_runs by role / backend")
    for col in (
        "role", "backend", "calls", "ok", "errors",
        "avg_latency_ms", "tokens_in", "tokens_out", "total_cost_usd",
    ):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r.get("role")),
            str(r.get("backend")),
            str(r.get("calls")),
            str(r.get("ok")),
            str(r.get("errors")),
            f"{r.get('avg_latency_ms') or 0:.1f}",
            f"{int(r.get('tokens_in') or 0):,}",
            f"{int(r.get('tokens_out') or 0):,}",
            f"${r.get('total_cost_usd') or 0:.4f}",
        )
    console.print(table)
    console.print(
        f"[bold]equity[/bold] {s.get('latest_equity')} "
        f"[bold]cash[/bold] {s.get('latest_cash')} "
        f"[bold]open[/bold] {s.get('open_positions')} "
        f"[bold]signals_today[/bold] {s.get('signals_today')} "
        f"[bold]max_dd_pct[/bold] {md.get('min_drawdown_pct')}"
    )


@app.command()
def cost(
    days: int = typer.Option(30, "--days", help="Lookback window for daily breakdown"),
) -> None:
    """Show token and cost breakdown by model and by day.

    Token counts are *estimates* (≈ 1 token per 4 chars of prompt/response)
    since the Cursor SDK does not currently report per-call usage. Use the
    numbers for relative comparison ("Sonnet vs Composer"), not for line-
    item billing reconciliation.
    """
    cfg = cfg_module.load()
    with _open_journal(cfg) as j:
        by_model = j.query(
            "SELECT model, backend, calls, ok, tokens_in, tokens_out, "
            " cost_usd, last_call_ts FROM v_cost_by_model "
            "ORDER BY cost_usd DESC, calls DESC"
        )
        daily = j.query(
            "SELECT day, calls, tokens_in, tokens_out, cost_usd "
            "FROM v_cost_daily WHERE day >= date('now', ?) "
            "ORDER BY day DESC",
            (f"-{int(days)} days",),
        )
        totals = j.query(
            "SELECT COUNT(*) AS calls, SUM(COALESCE(tokens_in,0)) AS tokens_in, "
            " SUM(COALESCE(tokens_out,0)) AS tokens_out, "
            " ROUND(SUM(COALESCE(cost_usd,0)),6) AS cost_usd FROM agent_runs"
        )

    t1 = Table(title="cost by model / backend")
    for col in ("model", "backend", "calls", "ok", "tokens_in", "tokens_out", "cost_usd", "last_call_ts"):
        t1.add_column(col)
    for r in by_model:
        t1.add_row(
            str(r.get("model")),
            str(r.get("backend")),
            str(r.get("calls")),
            str(r.get("ok")),
            f"{int(r.get('tokens_in') or 0):,}",
            f"{int(r.get('tokens_out') or 0):,}",
            f"${r.get('cost_usd') or 0:.6f}",
            str(r.get("last_call_ts") or "")[:19],
        )
    console.print(t1)

    t2 = Table(title=f"daily cost (last {days} days)")
    for col in ("day", "calls", "tokens_in", "tokens_out", "cost_usd"):
        t2.add_column(col)
    for r in daily:
        t2.add_row(
            str(r.get("day")),
            str(r.get("calls")),
            f"{int(r.get('tokens_in') or 0):,}",
            f"{int(r.get('tokens_out') or 0):,}",
            f"${r.get('cost_usd') or 0:.6f}",
        )
    console.print(t2)

    if totals:
        t = totals[0]
        console.print(
            f"[bold]total[/bold] calls={t.get('calls')} "
            f"tokens_in={int(t.get('tokens_in') or 0):,} "
            f"tokens_out={int(t.get('tokens_out') or 0):,} "
            f"cost=[green]${t.get('cost_usd') or 0:.6f}[/green] "
            f"[dim](estimated)[/dim]"
        )


@app.command()
def discord() -> None:
    """Start the Discord slash-command bot (blocking).

    Requires ``DISCORD_BOT_TOKEN``. Set ``DISCORD_GUILD_ID`` for instant
    command registration in your private server. Optionally restrict
    trade-altering commands by listing user ids in ``DISCORD_ALLOWED_USERS``
    (comma-separated). The bot is independent of the daemon — you can run
    either or both.
    """
    try:
        from swarm import discord_bot
    except ImportError as e:
        console.print(f"[red]discord.py not installed:[/red] {e}")
        console.print("Install with: pip install discord.py>=2.4")
        raise typer.Exit(code=2)
    discord_bot.run()


@app.command()
def dashboard(
    out: Optional[Path] = typer.Option(
        None,
        "--out",
        help="Destination .html path (defaults to ``<data_dir>/reports/dashboard.html``).",
        file_okay=True,
        dir_okay=False,
    ),
) -> None:
    """Write a static HTML performance dashboard (PnL views, trades, token costs).

    Offline — reads SQLite only."""
    cfg = cfg_module.load()
    from swarm.reporting.dashboard import write_performance_html

    journal = _open_journal(cfg)
    dest = Path(out) if out is not None else (cfg.app.data_dir / "reports" / "dashboard.html")
    try:
        write_performance_html(cfg=cfg, journal=journal, path=dest)
    finally:
        journal.close()
    console.print(f"[green]dashboard written:[/green] {dest.resolve()}")


@app.command("reset-journal")
def reset_journal(
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Required. Permanently delete the SQLite journal.",
    ),
) -> None:
    """Wipe the **local** journal (``swarm.db``): bars cache, news, signals, trades, embeddings,
    agent run audit. Does **not** close orders or resize balance at Alpaca —
    reset/flatten Alpaca Paper in their UI if needed."""
    cfg = cfg_module.load()
    if not yes:
        console.print(
            "[yellow]Abort:[/yellow] refuse to wipe without [bold]--yes[/bold].\n"
            f"Would delete journal under [cyan]{cfg.app.data_dir.resolve()}[/cyan]. "
            "[dim]Alpaca positions/cash unchanged.[/dim]"
        )
        raise typer.Exit(code=2)

    root = cfg.app.data_dir / "swarm.db"
    removed: list[str] = []
    for p in (root, Path(str(root) + "-wal"), Path(str(root) + "-shm")):
        try:
            if p.exists():
                p.unlink()
                removed.append(str(p.resolve()))
        except OSError as e:
            console.print(f"[red]failed[/red] {p}: {e}")
            raise typer.Exit(code=1) from e

    if removed:
        console.print("[green]removed:[/green] " + " \n ".join(removed))
    else:
        console.print("[dim]no swarm.db files found — journal already absent[/dim]")

    if cfg.providers.broker in ("alpaca_paper", "alpaca"):
        console.print(
            "[yellow]Note:[/yellow] `broker` is Alpaca — to match a '$1000 clean slate' on the broker, "
            "use Alpaca Paper [bold]Reset account[/bold] (or flatten positions there). "
            "Local `starting_cash` in config only applies when `broker=\"paper\"`."
        )


@app.command("alert-test")
def alert_test() -> None:
    """Send a Discord webhook smoke test."""
    cfg = cfg_module.load()
    try:
        ok = send_test_alert(cfg)
    except AlertError as e:
        console.print(f"[red]alert failed:[/red] {e}")
        raise typer.Exit(code=2)

    if ok:
        console.print("[green]Discord alert sent.[/green]")
    else:
        console.print("[yellow]alerts disabled or provider is not discord[/yellow]")


@app.command()
def notify(
    message: list[str] = typer.Argument(..., help="Words to post (joined with spaces)."),
    no_mention: bool = typer.Option(
        False, "--no-mention", help="Do not prefix with <@user_id> ping.",
    ),
) -> None:
    """Post a one-off message through the **Discord bot** to a text channel.

    Set ``DISCORD_BOT_TOKEN`` (same as ``swarm discord``) and
    ``DISCORD_NOTIFY_CHANNEL_ID`` (numeric channel snowflake). If
    ``DISCORD_MENTION_USER_ID`` is set, you get an @ ping at the start.

    This does **not** keep the bot online — it connects, sends, exits. An agent or
    local script can run ``swarm notify "…"`` at the end of a long job."""
    cfg = cfg_module.load()
    try:
        from swarm.alerts.discord_bot_notify import notify_via_discord_bot
    except ImportError as e:
        console.print(f"[red]discord.py missing:[/red] {e}")
        raise typer.Exit(code=2)
    text = " ".join(message).strip()
    if not text:
        console.print("[red]message is empty[/red]")
        raise typer.Exit(code=2)
    try:
        notify_via_discord_bot(cfg, text, mention=not no_mention)
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]notify failed:[/red] {e}")
        raise typer.Exit(code=2)
    console.print("[green]Discord notify sent.[/green]")


@app.command()
def reflect(trade_id: int = typer.Argument(..., help="trades.id of a closed trade")) -> None:
    """Run the Reflector agent on a closed trade and store the reflection."""
    cfg = cfg_module.load()
    bridge = build_bridge(cfg)
    journal = _open_journal(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    try:
        rows = journal.query("SELECT * FROM trades WHERE id = ?", (trade_id,))
        if not rows:
            console.print(f"[red]no trade {trade_id}[/red]")
            raise typer.Exit(code=2)
        trade = rows[0]
        if trade.get("closed_at") is None:
            console.print(f"[red]trade {trade_id} is still open[/red]")
            raise typer.Exit(code=2)

        ctx = {
            "trade": trade,
            "symbol": {"ticker": trade.get("ticker"), "exchange": trade.get("exchange")},
        }

        result = run_agent(
            role="reflector",
            ctx=ctx,
            bridge=bridge,
            journal=journal,
            cfg=cfg,
        )
        if not result:
            console.print("[red]reflector failed[/red]")
            raise typer.Exit(code=2)

        rid = journal.insert_reflection(
            trade_id=trade_id,
            signal_id=trade.get("signal_id"),
            ticker=trade.get("ticker"),
            exchange=trade.get("exchange"),
            pnl=trade.get("realized_pnl"),
            pnl_pct=trade.get("realized_pnl_pct"),
            tags=list(result.get("tags") or []),
            note_text=result.get("summary", "")
            + ("\n\nWORKED: " + result.get("what_worked", "") if result.get("what_worked") else "")
            + ("\nFAILED: " + result.get("what_failed", "") if result.get("what_failed") else ""),
        )

        try:
            from swarm.storage.embeddings import index_text

            index_text(
                journal,
                ref_kind="reflection",
                ref_id=str(rid),
                text=result.get("summary", ""),
                embedder=embedder,
            )
        except Exception:
            pass

        console.print(Panel(RichJSON.from_data(result), title=f"reflection #{rid}"))
    finally:
        journal.close()


@app.command("close-trade")
def close_trade(
    trade_id: int = typer.Argument(..., help="Open trades.id to close at market"),
    reason: str = typer.Option("manual", "--reason", help="closed_reason label"),
) -> None:
    """Close an **open** trade at market and record it in the journal."""
    cfg = cfg_module.load()
    from swarm.agents.orchestrator import close_trade_at_market

    journal = _open_journal(cfg)
    broker = build_broker(cfg)
    market = build_market_data(cfg)
    bridge = build_bridge(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    try:
        rows = journal.query("SELECT * FROM trades WHERE id = ?", (int(trade_id),))
        if not rows:
            console.print(f"[red]no trade {trade_id}[/red]")
            raise typer.Exit(code=2)
        trade = rows[0]
        if trade.get("closed_at") is not None:
            console.print(f"[yellow]trade {trade_id} already closed[/yellow]")
            raise typer.Exit(code=0)

        rid = close_trade_at_market(
            cfg=cfg,
            journal=journal,
            broker=broker,
            market=market,
            bridge=bridge,
            embedder=embedder,
            trade_row=trade,
            closed_reason=str(reason or "manual"),
            notify=True,
        )
        console.print(f"[green]closed[/green] trade_id={trade_id} reflection_id={rid}")
    finally:
        journal.close()


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
