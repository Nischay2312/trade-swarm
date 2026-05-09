"""APScheduler-based daemon.

Three recurring jobs:

* **prices** — refresh recent bars for the watchlist (cheap, runs often).
* **mark_to_market** — write account snapshots so the drawdown view has data.
* **tick** — run the analysis pipeline for each watchlist symbol.

Plus a one-off **bootstrap** at startup that backfills bars and seeds
embeddings on existing news so the first tick has context.

Concurrency: APScheduler's BlockingScheduler with a small ThreadPool.
Default `max_concurrent_ticks=1` serialises the LLM-heavy work so we
don't blow our token budget or hit rate limits while iterating.
"""

from __future__ import annotations

import logging
import signal
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler

from swarm.agents.bridge import build_bridge
from swarm.agents.orchestrator import (
    analyze,
    close_trade_at_market,
    horizon_expired,
    stop_take_exit_reason,
)
from dataclasses import replace
from swarm.config import Config, load as load_config
from swarm.core import AssetClass, Symbol
from swarm.curator import scan_journal_news_rows
from swarm.execution_guards import execution_block_reason
from swarm.providers import build_broker, build_market_data, build_news
from swarm.storage import Journal
from swarm.storage.embeddings import build_embedder, index_text


log = logging.getLogger("swarm.daemon")


# ---------------------------------------------------------------------------
# Watchlist helpers
# ---------------------------------------------------------------------------


def effective_watchlist(cfg: Config, journal: Journal) -> list[Symbol]:
    """Static ``[[watchlist]]`` plus SQLite ``discovery_candidates`` when enabled."""

    seen: set[str] = set()
    out: list[Symbol] = []

    if not cfg.discovery.enabled:
        return cfg.watchlist if cfg.watchlist else journal.get_watchlist()

    for s in cfg.watchlist:
        if s.key not in seen:
            out.append(s)
            seen.add(s.key)

    ttl = max(6, cfg.discovery.ttl_hours)
    ml = max(1, cfg.discovery.merge_limit)
    for tic in journal.list_discovery_tickers(limit=ml, max_age_hours=ttl):
        sym = Symbol(
            ticker=tic,
            exchange="",
            asset_class=AssetClass.EQUITY,
            currency="USD",
        )
        if sym.key not in seen:
            seen.add(sym.key)
            out.append(sym)

    return out if out else journal.get_watchlist()


# ---------------------------------------------------------------------------
# Job functions — top-level so APScheduler can pickle/serialize references.
# ---------------------------------------------------------------------------


def job_refresh_prices(cfg: Config) -> None:
    md = build_market_data(cfg)
    journal = Journal(cfg.app.data_dir / "swarm.db")
    try:
        watchlist = effective_watchlist(cfg, journal)
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=10)  # rolling refresh window
        total = 0
        for sym in watchlist:
            try:
                bars = md.get_bars(sym, start, end)
                total += journal.upsert_bars(bars, provider=md.name)
            except Exception as e:  # noqa: BLE001
                log.warning("price refresh failed for %s: %s", sym.ticker, e)
        log.info("prices: refreshed %d watchlist symbols, %d bars cached", len(watchlist), total)
    finally:
        journal.close()


def job_refresh_news(cfg: Config) -> None:
    try:
        np = build_news(cfg)
    except Exception as e:  # noqa: BLE001  # ProviderError etc. if key missing
        log.warning("news provider unavailable: %s", e)
        return
    if np is None:
        return
    journal = Journal(cfg.app.data_dir / "swarm.db")
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    try:
        watchlist = effective_watchlist(cfg, journal)
        items = []
        try:
            items = np.feed(watchlist, since=datetime.now(timezone.utc) - timedelta(days=2))
        except Exception as e:  # noqa: BLE001
            log.warning("news feed failed: %s", e)
        n = journal.upsert_news(items)
        for it in items:
            try:
                index_text(
                    journal,
                    ref_kind="news",
                    ref_id=f"{it.source}:{it.id}",
                    text=f"{it.title} — {it.summary}",
                    embedder=embedder,
                )
            except Exception:
                continue
        log.info("news: %d items upserted, %d indexed", n, len(items))
    finally:
        journal.close()


def job_mark_to_market(cfg: Config) -> None:
    broker = build_broker(cfg)
    journal = Journal(cfg.app.data_dir / "swarm.db")
    try:
        snap = broker.account_snapshot()
        journal.record_snapshot(snap)
        log.info(
            "mtm: cash=%.2f equity=%.2f %s",
            snap.cash, snap.equity, snap.currency,
        )
    finally:
        journal.close()


def job_close_due_trades(cfg: Config) -> None:
    """Close trades whose declared horizon has expired and run the
    Reflector on each one. Idempotent: trades that are already closed are
    skipped, and a transient broker / Reflector error simply leaves the
    trade open for the next pass."""
    bridge = build_bridge(cfg)
    md = build_market_data(cfg)
    broker = build_broker(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    journal = Journal(cfg.app.data_dir / "swarm.db")
    try:
        open_trades = journal.open_trades()
        if not open_trades:
            return
        closed = 0
        for trade in open_trades:
            if not horizon_expired(
                str(trade.get("opened_at") or ""),
                str(trade.get("horizon") or "") or None,
            ):
                continue
            try:
                close_trade_at_market(
                    cfg=cfg,
                    journal=journal,
                    broker=broker,
                    market=md,
                    bridge=bridge,
                    embedder=embedder,
                    trade_row=trade,
                    closed_reason="horizon",
                    notify=True,
                )
                closed += 1
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "close-due-trades: trade %s failed: %s",
                    trade.get("id"), e,
                )
        if closed:
            log.info("close-due-trades: closed %d trade(s)", closed)
    finally:
        journal.close()


def job_stop_take_exits(cfg: Config) -> None:
    """Close open trades whose stop or take-profit level was touched."""
    bridge = build_bridge(cfg)
    md = build_market_data(cfg)
    broker = build_broker(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    journal = Journal(cfg.app.data_dir / "swarm.db")
    closed = 0
    try:
        for trade in journal.open_trades():
            ticker = str(trade.get("ticker") or "")
            if not ticker:
                continue
            if trade.get("stop_price") is None and trade.get(
                "take_profit_price"
            ) is None:
                continue
            sym = Symbol(ticker=ticker, exchange=str(trade.get("exchange") or ""))
            try:
                last = float(md.get_quote(sym).last)
            except Exception as e:  # noqa: BLE001
                log.warning("stop/take: quote failed %s — %s", ticker, e)
                continue
            hit = stop_take_exit_reason(trade, last)
            if not hit:
                continue
            try:
                close_trade_at_market(
                    cfg=cfg,
                    journal=journal,
                    broker=broker,
                    market=md,
                    bridge=bridge,
                    embedder=embedder,
                    trade_row=trade,
                    closed_reason=hit,
                    notify=True,
                )
                closed += 1
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "stop/take: close trade id=%s failed: %s", trade.get("id"), e
                )
        if closed:
            log.info("stop/take exits: closed %d trade(s)", closed)
    finally:
        journal.close()


def job_curator_scan(cfg: Config) -> None:
    """Log keyword headline hits (see ``[curator]`` in config)."""
    if not cfg.curator.enabled or not cfg.curator.block_keywords:
        return
    journal = Journal(cfg.app.data_dir / "swarm.db")
    try:
        rows = journal.query(
            "SELECT title, summary, ts FROM news ORDER BY ts DESC LIMIT 400"
        )
        hits = scan_journal_news_rows(rows, cfg.curator.block_keywords)
        if hits:
            sample = "; ".join(hits[:5])
            log.warning(
                "curator: %d headline keyword hit(s); sample — %s",
                len(hits),
                sample[:800],
            )
    finally:
        journal.close()


def job_discovery(cfg: Config) -> None:
    """Poll Finnhub + optional Reddit/RSS → ``discovery_candidates`` table."""
    if not cfg.discovery.enabled:
        return

    try:
        from swarm.discovery.ingest import harvest_discovery_pairs
    except ImportError:
        log.warning("discovery module missing")
        return

    pairs: list[tuple[str, str]]
    try:
        pairs = harvest_discovery_pairs(cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("discovery ingest failed: %s", e)
        return

    journal = Journal(cfg.app.data_dir / "swarm.db")
    try:
        if pairs:
            journal.bump_discovery_candidates(pairs)
        ttl = max(12, cfg.discovery.ttl_hours)
        removed = journal.prune_discovery_candidates(older_than_hours=ttl)
        uniq = len({p[0] for p in pairs})
        log.info(
            "discovery: %d bumps (~%d tickers); pruned stale=%d",
            len(pairs),
            uniq,
            removed,
        )
    finally:
        journal.close()


def job_tick(cfg: Config) -> None:
    """Run the orchestrator pipeline for every watchlist symbol."""
    bridge = build_bridge(cfg)
    md = build_market_data(cfg)
    broker = build_broker(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    journal = Journal(cfg.app.data_dir / "swarm.db")
    try:
        watchlist = effective_watchlist(cfg, journal)
        if not watchlist:
            log.warning("tick: empty watchlist")
            return
        # If portfolio PM is enabled, suppress per-symbol auto-open. The PM step
        # will decide what to open/close across the whole book.
        tick_cfg = cfg
        if cfg.portfolio.enabled and cfg.agents.auto_open_paper:
            tick_cfg = replace(cfg, agents=replace(cfg.agents, auto_open_paper=False))

        results: list[dict] = []
        for sym in watchlist:
            try:
                result = analyze(
                    sym,
                    cfg=tick_cfg,
                    journal=journal,
                    bridge=bridge,
                    broker=broker,
                    market=md,
                    embedder=embedder,
                )
                results.append(result)
                tag = result.get("skipped") or (
                    f"signal={result.get('signal_id')}"
                    f" trade={result.get('trade_id')}"
                )
                log.info("tick %s: %s", sym.ticker, tag)
            except Exception as e:  # noqa: BLE001
                log.exception("tick failed for %s: %s", sym.ticker, e)

        # Portfolio manager step: rotate + (paper) execute across symbols.
        if cfg.portfolio.enabled:
            try:
                from swarm.agents.orchestrator import run_agent

                pm_ctx = {
                    "candidates": [
                        r
                        for r in results
                        if isinstance(r, dict) and r.get("signal_id") is not None
                    ],
                    "open_trades": journal.open_trades(),
                    "account": vars(broker.account_snapshot()),
                    "limits": {
                        "max_positions": cfg.portfolio.max_positions,
                        "max_actions": cfg.portfolio.max_actions_per_tick,
                    },
                }
                pm = run_agent(
                    role="pm",
                    ctx=pm_ctx,
                    bridge=bridge,
                    journal=journal,
                    cfg=cfg,
                )
                if pm and pm.get("actions"):
                    _apply_pm_actions(
                        cfg=cfg,
                        journal=journal,
                        broker=broker,
                        market=md,
                        bridge=bridge,
                        embedder=embedder,
                        actions=list(pm.get("actions") or []),
                    )
            except Exception as e:  # noqa: BLE001
                log.warning("pm step failed: %s", e)
    finally:
        journal.close()


def _apply_pm_actions(
    *,
    cfg: Config,
    journal: Journal,
    broker,
    market,
    bridge,
    embedder,
    actions: list[dict],
) -> None:
    """Execute PM actions as paper trades (market orders), journaling everything.

    Deterministic overlays:
    - drawdown circuit breaker (pause opens)
    - volatility-target sizing + per-name cap
    - correlation cap vs existing book (20d returns from cached bars)
    - optional sector caps via cfg.portfolio.sector_map (best-effort, manual)
    """
    import uuid
    from datetime import datetime, timezone

    from swarm.agents.orchestrator import position_open_for_symbol
    from swarm.core import AssetClass, Order, OrderType, Side, Symbol
    from swarm.portfolio import (
        corr,
        pct_returns_from_closes,
        realized_vol_pct,
        should_pause_opens,
        vol_target_qty,
    )

    max_actions = max(0, int(cfg.portfolio.max_actions_per_tick))
    applied = 0
    attempted = 0
    skipped: dict[str, int] = {}
    errors: dict[str, int] = {}

    open_trades = {int(t["id"]): t for t in journal.open_trades() if t.get("id")}
    open_trade_list = list(open_trades.values())

    # Drawdown circuit breaker from account snapshots (best-effort).
    dd_pct = 0.0
    try:
        lookback = max(3, int(cfg.portfolio.drawdown_lookback_days))
        rows = journal.query(
            "SELECT equity FROM account_snapshots WHERE ts >= datetime('now', ?) "
            "ORDER BY ts DESC LIMIT 800",
            (f"-{lookback} days",),
        )
        equities = [
            float(r.get("equity") or 0.0) for r in rows if (r.get("equity") or 0)
        ]
        if equities:
            cur = equities[0]
            peak = max(equities)
            if peak > 0:
                dd_pct = (cur / peak - 1.0) * 100.0
    except Exception:
        dd_pct = 0.0
    pause_opens = should_pause_opens(
        drawdown_pct=dd_pct,
        pause_below_pct=float(cfg.portfolio.pause_on_drawdown_pct),
    )
    if pause_opens:
        log.info(
            "pm: pause_opens=True (drawdown_pct=%.2f%% <= threshold %.2f%%)",
            float(dd_pct),
            float(cfg.portfolio.pause_on_drawdown_pct),
        )

    # Log the raw PM proposal (bounded).
    try:
        preview = [
            {
                "action": a.get("action"),
                "ticker": a.get("ticker"),
                "side": a.get("side"),
                "qty": a.get("qty"),
                "signal_id": a.get("signal_id"),
                "trade_id": a.get("trade_id"),
                "reason": a.get("reason"),
            }
            for a in (actions or [])[:max_actions]
            if isinstance(a, dict)
        ]
        log.info("pm: proposed %d action(s): %s", len(preview), preview)
    except Exception:
        pass

    for a in actions[:max_actions]:
        if not isinstance(a, dict):
            skipped["invalid_action_type"] = skipped.get("invalid_action_type", 0) + 1
            continue
        act = str(a.get("action") or "")

        if act == "close":
            tid = a.get("trade_id")
            if isinstance(tid, int) and tid in open_trades:
                attempted += 1
                log.info(
                    "pm: CLOSE trade_id=%s ticker=%s reason=%s",
                    tid,
                    open_trades[tid].get("ticker"),
                    str(a.get("reason") or cfg.portfolio.close_reason),
                )
                rid = close_trade_at_market(
                    cfg=cfg,
                    journal=journal,
                    broker=broker,
                    market=market,
                    bridge=bridge,
                    embedder=embedder,
                    trade_row=open_trades[tid],
                    closed_reason=cfg.portfolio.close_reason,
                    notify=True,
                )
                if rid is None:
                    errors["close_failed"] = errors.get("close_failed", 0) + 1
                else:
                    applied += 1
            else:
                skipped["close_trade_not_found"] = skipped.get("close_trade_not_found", 0) + 1
            continue

        if act != "open":
            skipped["non_open_close_action"] = skipped.get("non_open_close_action", 0) + 1
            continue

        if pause_opens:
            skipped["paused_by_drawdown"] = skipped.get("paused_by_drawdown", 0) + 1
            continue

        tic = str(a.get("ticker") or "").strip().upper().lstrip("$")
        side_s = str(a.get("side") or "")
        sig = a.get("signal_id")
        try:
            qty_f = float(a.get("qty") or 0.0)
        except Exception:
            qty_f = 0.0
        if not tic or side_s not in ("buy", "sell") or qty_f <= 0:
            skipped["invalid_open_fields"] = skipped.get("invalid_open_fields", 0) + 1
            continue

        sym = Symbol(ticker=tic, exchange="", asset_class=AssetClass.EQUITY, currency="USD")
        if position_open_for_symbol(broker, journal, sym):
            skipped["already_open"] = skipped.get("already_open", 0) + 1
            continue

        # Correlation cap vs existing open trades (based on cached bars).
        try:
            cand_bars = journal.recent_bars(sym, limit=30)
            cand_closes = [float(b.close) for b in cand_bars if b.close is not None]
            cand_rets = pct_returns_from_closes(cand_closes, lookback=21)
            if cand_rets:
                too_corr = False
                for t in open_trade_list:
                    t_sym = Symbol(
                        ticker=str(t.get("ticker") or ""),
                        exchange=str(t.get("exchange") or ""),
                    )
                    t_bars = journal.recent_bars(t_sym, limit=30)
                    t_closes = [float(b.close) for b in t_bars if b.close is not None]
                    t_rets = pct_returns_from_closes(t_closes, lookback=21)
                    c = corr(cand_rets, t_rets)
                    if c is not None and c >= float(cfg.portfolio.corr_max):
                        too_corr = True
                        break
                if too_corr:
                    skipped["corr_capped"] = skipped.get("corr_capped", 0) + 1
                    continue
        except Exception:
            pass

        # Vol-target sizing + cap: never exceed PM qty, and never exceed portfolio cap.
        qty_requested = float(qty_f)
        cap_qty = None
        price_used = None
        vol_used = None
        try:
            snap = broker.account_snapshot()
            equity = float(getattr(snap, "equity", 0.0) or 0.0)
            price = 0.0
            try:
                cand_bars = journal.recent_bars(sym, limit=1)
                if cand_bars:
                    price = float(cand_bars[0].close or 0.0)
            except Exception:
                price = 0.0
            if price <= 0:
                try:
                    price = float(market.get_quote(sym).last)
                except Exception:
                    price = 0.0
            price_used = float(price) if price else None

            vol_pct = None
            try:
                cand_bars = journal.recent_bars(sym, limit=30)
                closes = [float(b.close) for b in cand_bars if b.close is not None]
                vol_pct = realized_vol_pct(pct_returns_from_closes(closes, lookback=21))
            except Exception:
                vol_pct = None
            vol_used = float(vol_pct) if isinstance(vol_pct, (int, float)) else None

            cap_qty = vol_target_qty(
                equity=equity,
                price=price,
                max_position_pct=float(cfg.portfolio.max_position_pct),
                vol_lookback_pct=vol_pct,
                target_vol_pct=float(cfg.portfolio.target_vol_20d_pct),
            )
            if cap_qty > 0:
                qty_f = min(qty_f, cap_qty)
        except Exception:
            pass

        if qty_f <= 0:
            skipped["sized_to_zero"] = skipped.get("sized_to_zero", 0) + 1
            continue

        est_open: Optional[float] = None
        if isinstance(price_used, (int, float)) and price_used and float(price_used) > 0:
            est_open = float(price_used) * float(qty_f)
        op = "open_buy" if side_s == "buy" else "open_sell"
        br = execution_block_reason(
            cfg, broker, op=op, est_notional_usd=est_open, trade_row=None
        )
        if br:
            skipped["execution_guard"] = skipped.get("execution_guard", 0) + 1
            log.warning("pm: OPEN blocked %s: %s", sym.ticker, br)
            continue

        attempted += 1
        log.info(
            "pm: OPEN %s side=%s signal_id=%s qty_req=%.6g qty_final=%.6g cap_qty=%s price=%s vol20d_pct=%s reason=%s",
            sym.ticker,
            side_s,
            str(sig) if sig is not None else "",
            qty_requested,
            float(qty_f),
            f"{float(cap_qty):.6g}" if isinstance(cap_qty, (int, float)) else "",
            f"{float(price_used):.6g}" if isinstance(price_used, (int, float)) else "",
            f"{float(vol_used):.3g}" if isinstance(vol_used, (int, float)) else "",
            str(a.get("reason") or ""),
        )
        order = Order(
            symbol=sym,
            side=Side(side_s),
            qty=float(qty_f),
            type=OrderType.MARKET,
            client_id=str(uuid.uuid4()),
        )
        try:
            result = broker.submit_order(order)
        except Exception as e:
            errors["broker_submit_order"] = errors.get("broker_submit_order", 0) + 1
            log.warning("pm: OPEN broker rejected %s %s qty=%.6g: %s", side_s, sym.ticker, float(qty_f), e)
            continue

        signal_id = int(sig) if isinstance(sig, int) else None
        journal.record_order(result, signal_id=signal_id)
        for f in broker.list_recent_fills():
            if f.order_client_id == result.client_id:
                journal.record_fill(f)

        horizon = ""
        stop_price = None
        take_profit = None
        if signal_id:
            try:
                row = journal.query(
                    "SELECT payload_json, horizon FROM signals WHERE id = ?",
                    (signal_id,),
                )
                if row:
                    import json as _json

                    payload = _json.loads(row[0].get("payload_json") or "{}") or {}
                    analyst = payload.get("analyst") or {}
                    horizon = str(row[0].get("horizon") or "") or str(analyst.get("horizon") or "")
                    stop_price = analyst.get("stop_price")
                    take_profit = analyst.get("target_price")
            except Exception:
                pass

        journal.open_trade(
            signal_id=signal_id,
            symbol=sym,
            side=side_s,
            qty=float(qty_f),
            open_order_cid=str(result.client_id),
            avg_open_price=float(result.avg_fill_price or 0.0),
            opened_at=result.filled_at or datetime.now(timezone.utc),
            horizon=horizon,
            stop_price=float(stop_price) if isinstance(stop_price, (int, float)) else None,
            take_profit_price=float(take_profit) if isinstance(take_profit, (int, float)) else None,
        )
        journal.record_snapshot(broker.account_snapshot())
        applied += 1

    log.info(
        "pm: summary proposed=%d attempted=%d applied=%d skipped=%s errors=%s",
        len(actions[:max_actions]),
        attempted,
        applied,
        skipped,
        errors,
    )


def job_maintainer(cfg: Config) -> None:
    """Bundle feedback + log tail; optionally run `[maintainer].repair_command`."""
    if not cfg.maintainer.enabled:
        return
    from swarm.maintainer import run_maintainer_cycle

    try:
        summary = run_maintainer_cycle(cfg)
        log.info("maintainer: %s", summary)
    except Exception as e:  # noqa: BLE001
        log.warning("maintainer: failed: %s", e)


# ---------------------------------------------------------------------------
# Daemon entry
# ---------------------------------------------------------------------------


def run(cfg: Optional[Config] = None) -> None:
    cfg = cfg or load_config()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
    )

    # Resolve the bridge once at startup so we can log which backend was
    # actually picked. ``backend = "auto"`` may resolve to sdk / cli / stub
    # depending on environment and a built agents-bridge — surfacing that
    # in the log is the difference between "is this hitting the LLM?" and
    # "why don't I see a charge on my account?".
    resolved_backend = build_bridge(cfg).name

    # Bootstrap so the first tick has data + embeddings.
    log.info("bootstrap: refreshing prices and news")
    try:
        job_discovery(cfg)
        job_refresh_prices(cfg)
        job_refresh_news(cfg)
        job_mark_to_market(cfg)
        # Run one cycle immediately so you don't wait for the first interval tick.
        log.info("bootstrap: running immediate tick")
        job_tick(cfg)
    except Exception as e:  # noqa: BLE001
        log.warning("bootstrap step failed: %s", e)

    scheduler = BlockingScheduler(
        executors={
            "default": ThreadPoolExecutor(max_workers=cfg.daemon.max_concurrent_ticks),
        },
        timezone="UTC",
    )
    # Allow jobs to run a bit late without being dropped ("missed").
    # On Windows, short scheduling jitter (a few seconds) is common.
    grace = max(30, int(cfg.daemon.snapshot_minutes) * 60)

    scheduler.add_job(
        job_refresh_prices, "interval",
        minutes=cfg.daemon.snapshot_minutes,
        kwargs={"cfg": cfg}, id="prices", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    scheduler.add_job(
        job_refresh_news, "interval",
        minutes=cfg.daemon.news_minutes,
        kwargs={"cfg": cfg}, id="news", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    scheduler.add_job(
        job_mark_to_market, "interval",
        minutes=cfg.daemon.snapshot_minutes,
        kwargs={"cfg": cfg}, id="mtm", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    scheduler.add_job(
        job_tick, "interval",
        minutes=cfg.daemon.tick_minutes,
        kwargs={"cfg": cfg}, id="tick", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    # Trade close + reflection runs on a fast cadence so a finished
    # intraday position doesn't sit open for an hour. The job is cheap when
    # there's nothing to close, so the floor of 1 minute is fine.
    scheduler.add_job(
        job_close_due_trades, "interval",
        minutes=max(1, cfg.daemon.snapshot_minutes),
        kwargs={"cfg": cfg}, id="close-due", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    scheduler.add_job(
        job_stop_take_exits, "interval",
        minutes=max(1, cfg.daemon.snapshot_minutes),
        kwargs={"cfg": cfg}, id="stop-take", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    scheduler.add_job(
        job_curator_scan, "interval",
        minutes=max(15, cfg.daemon.news_minutes),
        kwargs={"cfg": cfg}, id="curator-scan", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    scheduler.add_job(
        job_discovery, "interval",
        minutes=max(15, cfg.discovery.discovery_interval_minutes),
        kwargs={"cfg": cfg}, id="discovery", max_instances=1, coalesce=True,
        misfire_grace_time=grace,
    )
    if cfg.maintainer.enabled:
        m_m = max(5, int(cfg.maintainer.interval_minutes))
        scheduler.add_job(
            job_maintainer, "interval",
            minutes=m_m,
            kwargs={"cfg": cfg}, id="maintainer", max_instances=1, coalesce=True,
            misfire_grace_time=grace,
        )

    def _shutdown(signum, _frame):
        log.info("received signal %s — shutting down", signum)
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    log.info("daemon started: tick=%dm news=%dm prices/mtm=%dm close-due/stop=%dm "
        "curator=%dm discovery=%dm enabled=%s backend=%s (agents.backend=%s) "
        "broker=%s auto_open_paper=%s execution_mode=%s maintainer=%s",
        cfg.daemon.tick_minutes,
        cfg.daemon.news_minutes,
        cfg.daemon.snapshot_minutes,
        max(1, cfg.daemon.snapshot_minutes),
        max(15, cfg.daemon.news_minutes),
        max(15, cfg.discovery.discovery_interval_minutes),
        cfg.discovery.enabled,
        resolved_backend,
        cfg.agents.backend,
        cfg.providers.broker,
        cfg.agents.auto_open_paper,
        cfg.execution.mode,
        cfg.maintainer.enabled,
    )
    scheduler.start()


if __name__ == "__main__":  # pragma: no cover
    run()
