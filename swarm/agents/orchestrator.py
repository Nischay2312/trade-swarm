"""The pipeline: build_context -> run_agent -> analyze(symbol).

Three responsibilities, kept separate:

1. ``build_context(symbol)`` — pulls everything an agent might want
   (bars, news, base-rate stats, similar reflections) into one dict.
   Pure read; no side effects.

2. ``run_agent(role, ctx)`` — calls the bridge, validates the response
   with the role's Pydantic schema, records to ``agent_runs`` regardless
   of outcome. Retries once on validation failure.

3. ``analyze(symbol)`` — drives the scout->analyst->critic->risk pipeline,
   persists a signal, optionally opens a paper trade.

Every step writes to the journal. There are no in-memory secrets between
stages. That means: any stage can be replayed from the database, and any
stage failing doesn't lose the work the previous stages did.
"""

from __future__ import annotations

import logging
import time
import uuid
from math import sqrt
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pydantic import ValidationError

from swarm.alerts import (
    send_signal_alert,
    send_trade_closed,
    send_trade_opened,
)
from swarm.agents import prompts as prompt_builders
from swarm.agents.bridge import Bridge, BridgeRequest, build_bridge
from swarm.agents.schemas import OUTPUT_SCHEMAS
from swarm.config import Config, load as load_config
from swarm.curator import keyword_hits
from swarm.execution_guards import execution_block_reason
from swarm.core import (
    Bar,
    NewsItem,
    Order,
    OrderType,
    Side,
    Symbol,
)
from swarm.providers import build_broker, build_market_data, build_news
from swarm.providers.base import Broker, MarketDataProvider, NewsProvider
from swarm.storage import Journal
from swarm.storage.embeddings import (
    Embedder,
    build_embedder,
    index_text,
    query_similar,
)
from swarm.storage.stats import summary as stats_summary
from swarm.sentiment import summarize_headlines

log = logging.getLogger("swarm.orchestrator")


# ---------------------------------------------------------------------------
# Context assembly
# ---------------------------------------------------------------------------


def _bar_to_dict(b: Bar) -> dict[str, Any]:
    return {
        "ts": b.ts.isoformat(),
        "open": b.open,
        "high": b.high,
        "low": b.low,
        "close": b.close,
        "volume": b.volume,
        "tf": b.timeframe.value,
    }


def _news_to_dict(n: NewsItem) -> dict[str, Any]:
    return {
        "ts": n.ts.isoformat(),
        "source": n.source,
        "title": n.title,
        "summary": n.summary,
        "url": n.url,
    }


def _broker_has_long_or_short_tag(broker: Broker, symbol: Symbol) -> bool:
    """True if the broker lists a position keyed by ticker (exchange is lax)."""
    for p in broker.list_positions():
        if p.symbol.ticker == symbol.ticker:
            return True
    return False


def position_open_for_symbol(
    broker: Broker,
    journal: Journal,
    symbol: Symbol,
) -> bool:
    """Broker position **or** an open journaled trade (covers Alpaca/live drift)."""
    if _broker_has_long_or_short_tag(broker, symbol):
        return True
    return journal.has_open_trade_for(symbol)


def build_context(
    *,
    symbol: Symbol,
    journal: Journal,
    broker: Broker,
    market: MarketDataProvider,
    embedder: Embedder,
    cfg: Optional[Config] = None,
    bars_limit: int = 30,
    news_limit: int = 15,
) -> dict[str, Any]:
    """Pull everything the agents need from journal + adapters into one dict."""
    bars = journal.recent_bars(symbol, limit=bars_limit)
    if not bars:
        # Cold-start path — fetch + cache.
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=120)
        try:
            fresh = market.get_bars(symbol, start, end)
            journal.upsert_bars(fresh, provider=market.name)
            bars = journal.recent_bars(symbol, limit=bars_limit)
        except Exception:
            bars = []

    news = journal.recent_news_for(symbol.ticker, limit=news_limit)

    # Deterministic "trader-ish" features from cached bars (and best-effort quote).
    features: dict[str, Any] = {"bars_n": len(bars), "news_n": len(news)}
    try:
        if bars:
            # NOTE: Journal.recent_bars() returns chronological order (oldest->newest).
            closes = [float(b.close) for b in bars if b.close is not None]
            vols = [float(b.volume) for b in bars if b.volume is not None]
            if closes:
                last = closes[-1]
                features["last_close"] = last
                if len(closes) >= 2 and closes[-2]:
                    features["ret_1d_pct"] = (last / closes[-2] - 1.0) * 100.0
                if len(closes) >= 6 and closes[-6]:
                    features["ret_5d_pct"] = (last / closes[-6] - 1.0) * 100.0
                if len(closes) >= 21 and closes[-21]:
                    features["ret_20d_pct"] = (last / closes[-21] - 1.0) * 100.0

                # Simple realized volatility (daily close-to-close, pct) over last 20 bars.
                rets: list[float] = []
                window = min(len(closes) - 1, 20)
                if window > 0:
                    # last close-to-close returns, oldest->newest within the window
                    for i in range(len(closes) - window, len(closes)):
                        prev = closes[i - 1]
                        cur = closes[i]
                        if prev:
                            rets.append(cur / prev - 1.0)
                if len(rets) >= 2:
                    mu = sum(rets) / len(rets)
                    var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
                    features["vol_20d_pct"] = sqrt(var) * 100.0

            if vols:
                tail = vols[-20:]
                features["avg_vol_20d"] = sum(tail) / max(1, len(tail))
                features["last_vol"] = vols[-1]
                if features.get("avg_vol_20d"):
                    features["vol_spike_x"] = vols[-1] / float(features["avg_vol_20d"])
    except Exception:
        # Feature extraction is best-effort; never block agent pipeline.
        pass

    try:
        q = market.get_quote(symbol)
        features["quote_last"] = float(q.last)
        features["quote_ts"] = getattr(q.ts, "isoformat", lambda: str(q.ts))()
    except Exception:
        pass

    # Deterministic news sentiment + velocity (counts in last 24h/72h).
    try:
        headlines = [f"{n.title} {n.summary}".strip() for n in news if (n.title or n.summary)]
        s = summarize_headlines(headlines)
        features["news_sentiment"] = {
            "score": s.score,
            "pos_hits": s.pos_hits,
            "neg_hits": s.neg_hits,
            "headlines": s.headlines,
        }
        since_24h = datetime.now(timezone.utc) - timedelta(hours=24)
        since_72h = datetime.now(timezone.utc) - timedelta(hours=72)
        n24 = len(journal.recent_news_for(symbol.ticker, limit=200, since=since_24h))
        n72 = len(journal.recent_news_for(symbol.ticker, limit=400, since=since_72h))
        features["news_velocity"] = {
            "count_24h": n24,
            "count_72h": n72,
        }
    except Exception:
        pass

    # Discovery/reddit hype metrics from SQLite discovery_candidates.
    try:
        rows = journal.query(
            "SELECT mentions, source_tags, first_seen_ts, last_seen_ts "
            "FROM discovery_candidates WHERE ticker = ?",
            (symbol.ticker.upper(),),
        )
        if rows:
            r0 = rows[0]
            tags = str(r0.get("source_tags") or "")
            features["discovery"] = {
                "mentions": int(r0.get("mentions") or 0),
                "source_tags": tags,
                "first_seen_ts": r0.get("first_seen_ts"),
                "last_seen_ts": r0.get("last_seen_ts"),
                "reddit": ("reddit" in tags) or ("reddit_r/" in tags),
            }
    except Exception:
        pass

    # Pump/dump risk heuristic: high vol + volume spike + reddit hype + low hard news.
    try:
        vol = float(features.get("vol_20d_pct") or 0.0)
        spike = float(features.get("vol_spike_x") or 0.0)
        disc = features.get("discovery") or {}
        hype = int(disc.get("mentions") or 0) if isinstance(disc, dict) else 0
        n24 = ((features.get("news_velocity") or {}) if isinstance(features.get("news_velocity"), dict) else {}).get("count_24h", 0)
        n24_i = int(n24 or 0)
        features["pump_dump_risk"] = bool(vol >= 6.0 and spike >= 3.0 and hype >= 6 and n24_i <= 1)
    except Exception:
        pass

    thesis_seed = (
        f"{symbol.ticker} recent moves and news; "
        + " ".join(n.title for n in news[:5])
    )
    similar = query_similar(
        journal,
        text=thesis_seed,
        embedder=embedder,
        ref_kind="reflection",
        k=3,
    )
    similar_news = query_similar(
        journal,
        text=thesis_seed,
        embedder=embedder,
        ref_kind="news",
        k=3,
    )

    curator_warnings: list[str] = []
    if cfg is not None and cfg.curator.enabled and cfg.curator.block_keywords:
        news_dicts = [_news_to_dict(n) for n in news]
        curator_warnings = keyword_hits(
            keywords=cfg.curator.block_keywords,
            recent_news_dicts=news_dicts,
        )

    return {
        "symbol": {
            "ticker": symbol.ticker,
            "exchange": symbol.exchange,
            "asset_class": symbol.asset_class.value,
            "currency": symbol.currency,
        },
        "features": features,
        "recent_bars": [_bar_to_dict(b) for b in bars],
        "recent_news": [_news_to_dict(n) for n in news],
        "stats": stats_summary(journal),
        "similar_reflections": [
            {"score": h.score, "ts": h.ts, "text": h.text} for h in similar
        ],
        "similar_news": [
            {"score": h.score, "ts": h.ts, "text": h.text}
            for h in similar_news
        ],
        "has_open_position": position_open_for_symbol(broker, journal, symbol),
        "curator_warnings": curator_warnings,
    }


# ---------------------------------------------------------------------------
# Agent invocation
# ---------------------------------------------------------------------------


def run_agent(
    *,
    role: str,
    ctx: dict[str, Any],
    bridge: Bridge,
    journal: Journal,
    cfg: Config,
    extra: Optional[dict[str, Any]] = None,
    signal_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Call the bridge, validate against the role's Pydantic schema, log
    to ``agent_runs`` regardless of outcome. Returns the validated dict
    on success, or ``None`` on irrecoverable failure (caller decides
    whether to continue the pipeline).
    """

    schema_cls = OUTPUT_SCHEMAS.get(role)
    if schema_cls is None:
        raise ValueError(f"Unknown agent role {role!r}")

    prompt_fn = getattr(prompt_builders, role, None)
    if prompt_fn is None:
        raise ValueError(f"No prompt builder for role {role!r}")
    if role == "risk":
        prompt = prompt_fn(ctx, _risk_policy(cfg))
    else:
        prompt = prompt_fn(ctx)

    json_schema = schema_cls.model_json_schema()
    bridge_extra = {"context": ctx}
    if extra:
        bridge_extra.update(extra)
    if role == "risk":
        bridge_extra["policy"] = _risk_policy(cfg)

    sym = ctx.get("symbol") or {}
    request = BridgeRequest(
        role=role,
        prompt=prompt,
        schema=json_schema,
        model=cfg.agents.model,
        timeout_sec=cfg.agents.timeout_sec,
        extra=bridge_extra,
    )

    attempts = max(1, cfg.agents.retries + 1)
    last_error: Optional[str] = None
    last_response = None
    t_total = time.time()

    for attempt in range(attempts):
        resp = bridge.call(request)
        last_response = resp
        common_kwargs = {
            "role": role,
            "backend": resp.backend,
            "model": resp.model or cfg.agents.model,
            "ticker": sym.get("ticker"),
            "exchange": sym.get("exchange"),
            "request": {"prompt": prompt, "schema": json_schema},
            "latency_ms": resp.latency_ms,
            "cost_usd": resp.cost_usd,
            "signal_id": signal_id,
            "tokens_in": resp.tokens_in,
            "tokens_out": resp.tokens_out,
            "tokens_estimated": resp.tokens_estimated,
            "agent_id": resp.agent_id,
            "run_id": resp.run_id,
        }
        if not resp.ok:
            last_error = resp.error or "bridge returned ok=false"
            journal.record_agent_run(
                **common_kwargs,
                response=None,
                status="error",
                error_msg=last_error,
            )
            continue

        try:
            validated = schema_cls.model_validate(resp.data).model_dump()
        except ValidationError as e:
            last_error = f"schema validation failed: {e.errors()[:3]}"
            journal.record_agent_run(
                **common_kwargs,
                response=resp.data,
                status="invalid_json",
                error_msg=last_error,
            )
            continue

        journal.record_agent_run(
            **common_kwargs,
            response=validated,
            status="ok",
        )
        return validated

    # All attempts exhausted.
    return None


def _risk_policy(cfg: Config) -> dict[str, Any]:
    return {
        "min_confidence": cfg.risk.min_confidence,
        "max_position_pct": cfg.risk.max_position_pct,
        "max_sector_pct": cfg.risk.max_sector_pct,
        "earnings_blackout_days": cfg.risk.earnings_blackout_days,
        "curator_hard_block": bool(cfg.curator.enabled and cfg.curator.block_keywords),
    }


# ---------------------------------------------------------------------------
# Analysis pipeline
# ---------------------------------------------------------------------------


def analyze(
    symbol: Symbol,
    *,
    cfg: Optional[Config] = None,
    journal: Optional[Journal] = None,
    bridge: Optional[Bridge] = None,
    broker: Optional[Broker] = None,
    market: Optional[MarketDataProvider] = None,
    news: Optional[NewsProvider] = None,
    embedder: Optional[Embedder] = None,
) -> dict[str, Any]:
    """Run one full pipeline tick on ``symbol`` and return a structured
    summary the CLI / daemon can render. Persists everything along the
    way: agent_runs, signals, optionally orders + trades.

    Returns a dict like:
        {
            "symbol": "AAPL",
            "scout": {...} | None,
            "analyst": {...} | None,
            "critic": {...} | None,
            "risk": {...} | None,
            "signal_id": 42 | None,
            "trade_id": 7 | None,
            "skipped": "scout said not interesting" | None,
        }
    """

    cfg = cfg or load_config()
    owns_journal = journal is None
    journal = journal or Journal(cfg.app.data_dir / "swarm.db")
    bridge = bridge or build_bridge(cfg)
    market = market or build_market_data(cfg)
    broker = broker or build_broker(cfg)
    embedder = embedder or build_embedder(
        cfg.agents.embedding_model, cfg.agents.embedding_dim
    )
    if news is None:
        news = build_news(cfg)

    try:
        ctx = build_context(
            symbol=symbol,
            journal=journal,
            broker=broker,
            market=market,
            embedder=embedder,
            cfg=cfg,
        )

        # 1. Scout -----------------------------------------------------
        scout = run_agent(
            role="scout", ctx=ctx, bridge=bridge, journal=journal, cfg=cfg
        )
        if not scout:
            return {"symbol": symbol.ticker, "skipped": "scout failed"}
        if not scout.get("interesting"):
            return {
                "symbol": symbol.ticker,
                "scout": scout,
                "skipped": "scout: not interesting",
            }

        # 2. Analyst ---------------------------------------------------
        analyst = run_agent(
            role="analyst", ctx=ctx, bridge=bridge, journal=journal, cfg=cfg
        )
        if not analyst:
            return {
                "symbol": symbol.ticker,
                "scout": scout,
                "skipped": "analyst failed",
            }
        ctx["analyst"] = analyst

        # 3. Critic ----------------------------------------------------
        critic = run_agent(
            role="critic", ctx=ctx, bridge=bridge, journal=journal, cfg=cfg
        )
        ctx["critic"] = critic or {"confidence_delta": 0.0, "similar_priors": []}

        # 4. Risk ------------------------------------------------------
        risk = run_agent(
            role="risk", ctx=ctx, bridge=bridge, journal=journal, cfg=cfg
        )

        # 5. Persist signal -------------------------------------------
        accepted = bool(risk and risk.get("accepted"))
        signal_id = journal.insert_signal(
            symbol=symbol,
            side=str(analyst.get("side", "watch")),
            agent="orchestrator",
            payload={
                "scout": scout,
                "analyst": analyst,
                "critic": critic,
                "risk": risk,
            },
            confidence=float(analyst.get("confidence") or 0.0),
            horizon=str(analyst.get("horizon") or ""),
            thesis=str(analyst.get("thesis") or ""),
            accepted=accepted,
        )

        # Index the thesis so future Critic queries can retrieve it.
        try:
            index_text(
                journal,
                ref_kind="thesis",
                ref_id=str(signal_id),
                text=f"{symbol.ticker} {analyst.get('thesis', '')}",
                embedder=embedder,
            )
        except Exception:
            # Embedding failures must never take the loop down.
            pass

        # 6. Optional auto paper-open ---------------------------------
        trade_id: Optional[int] = None
        if accepted and cfg.agents.auto_open_paper:
            trade_id = _open_paper_trade(
                journal=journal,
                broker=broker,
                symbol=symbol,
                analyst=analyst,
                risk=risk or {},
                signal_id=signal_id,
                cfg=cfg,
            )

        result = {
            "symbol": symbol.ticker,
            "scout": scout,
            "analyst": analyst,
            "critic": critic,
            "risk": risk,
            "signal_id": signal_id,
            "trade_id": trade_id,
        }
        try:
            send_signal_alert(cfg, symbol=symbol.ticker, result=result)
        except Exception:
            # Alerting is best-effort. A Discord outage or missing webhook
            # must never break the trading loop or corrupt the journal.
            pass

        return result
    finally:
        if owns_journal:
            journal.close()


def _open_paper_trade(
    *,
    journal: Journal,
    broker: Broker,
    symbol: Symbol,
    analyst: dict,
    risk: dict,
    signal_id: int,
    cfg: Optional[Config] = None,
) -> Optional[int]:
    qty = risk.get("suggested_qty")
    if not qty or qty <= 0:
        return None

    side = analyst.get("side")
    if side not in ("buy", "sell"):
        return None

    order = Order(
        symbol=symbol,
        side=Side(side),
        qty=float(qty),
        type=OrderType.MARKET,
        client_id=str(uuid.uuid4()),
    )
    if cfg is not None:
        est: Optional[float] = None
        try:
            bars = journal.recent_bars(symbol, limit=1)
            if bars and bars[0].close is not None:
                est = float(bars[0].close) * float(qty)
        except Exception:
            est = None
        op = "open_buy" if side == "buy" else "open_sell"
        br = execution_block_reason(
            cfg, broker, op=op, est_notional_usd=est, trade_row=None
        )
        if br:
            log.warning(
                "_open_paper_trade blocked %s %s: %s",
                symbol.ticker,
                op,
                br,
            )
            return None
    try:
        result = broker.submit_order(order)
    except Exception:
        return None

    journal.record_order(result, signal_id=signal_id)
    for f in broker.list_recent_fills():
        if f.order_client_id == result.client_id:
            journal.record_fill(f)

    horizon = str(analyst.get("horizon") or "")

    def _as_opt_float(v: Any) -> Optional[float]:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str) and v.strip():
            try:
                return float(v.strip())
            except ValueError:
                return None
        return None

    stop_price = _as_opt_float(analyst.get("stop_price"))
    take_profit = _as_opt_float(analyst.get("target_price"))

    trade_id = journal.open_trade(
        signal_id=signal_id,
        symbol=symbol,
        side=str(side),
        qty=float(qty),
        open_order_cid=str(result.client_id),
        avg_open_price=float(result.avg_fill_price or 0.0),
        opened_at=result.filled_at or datetime.now(timezone.utc),
        horizon=horizon,
        stop_price=stop_price,
        take_profit_price=take_profit,
    )
    journal.record_snapshot(broker.account_snapshot())

    if cfg is not None:
        try:
            send_trade_opened(
                cfg,
                symbol=symbol.ticker,
                side=str(side),
                qty=float(qty),
                avg_price=float(result.avg_fill_price or 0.0),
                horizon=horizon or None,
                signal_id=signal_id,
                trade_id=trade_id,
            )
        except Exception:
            pass
    return trade_id


# ---------------------------------------------------------------------------
# Trade close + Reflector loop
# ---------------------------------------------------------------------------


def close_trade_at_market(
    *,
    cfg: Config,
    journal: Journal,
    broker: Broker,
    market: MarketDataProvider,
    bridge: Bridge,
    embedder: Embedder,
    trade_row: dict[str, Any],
    closed_reason: str = "horizon",
    notify: bool = True,
) -> Optional[int]:
    """Submit a market-close order for an open trade, record the close
    in the journal, and run the Reflector agent on the closed trade
    (so the system *learns* something from every closed position).

    Returns:
    - reflection id (int) when the trade closes and a reflection is stored
    - 0 when the trade closes but reflection fails/was skipped
    - None when the trade could not be closed (broker reject / bad row / already closed)

    Idempotent on already-closed trades: returns None and does nothing.
    """

    if trade_row.get("closed_at"):
        return None

    ticker = str(trade_row.get("ticker") or "")
    exchange = str(trade_row.get("exchange") or "")
    side = str(trade_row.get("side") or "")
    qty = float(trade_row.get("qty") or 0.0)
    if not ticker or qty <= 0 or side not in ("buy", "sell"):
        return None

    symbol = Symbol(ticker=ticker, exchange=exchange)
    close_side = Side.SELL if side == "buy" else Side.BUY

    order = Order(
        symbol=symbol,
        side=close_side,
        qty=qty,
        type=OrderType.MARKET,
        client_id=str(uuid.uuid4()),
    )
    block = execution_block_reason(
        cfg, broker, op="close", trade_row=trade_row
    )
    if block:
        log.warning(
            "close_trade_at_market: blocked close %s qty=%g: %s",
            ticker,
            qty,
            block,
        )
        return None
    try:
        result = broker.submit_order(order)
    except Exception as e:
        log.warning(
            "close_trade_at_market: broker rejected close %s qty=%g (%s): %s",
            ticker,
            qty,
            close_side.value,
            e,
        )
        return None

    journal.record_order(result, signal_id=trade_row.get("signal_id"))
    for f in broker.list_recent_fills():
        if f.order_client_id == result.client_id:
            journal.record_fill(f)

    avg_close = float(result.avg_fill_price or 0.0)
    closed_at = result.filled_at or datetime.now(timezone.utc)
    journal.close_trade(
        trade_id=int(trade_row["id"]),
        close_order_cid=str(result.client_id),
        avg_close_price=avg_close,
        closed_at=closed_at,
        closed_reason=closed_reason,
    )
    journal.record_snapshot(broker.account_snapshot())

    refreshed = journal.query(
        "SELECT * FROM trades WHERE id = ?", (int(trade_row["id"]),)
    )
    closed_row = refreshed[0] if refreshed else trade_row

    reflection_id: Optional[int] = None
    summary: str = ""
    tags: list[str] = []
    try:
        ctx = {
            "trade": dict(closed_row),
            "symbol": {"ticker": ticker, "exchange": exchange},
        }
        reflection = run_agent(
            role="reflector",
            ctx=ctx,
            bridge=bridge,
            journal=journal,
            cfg=cfg,
        )
        if reflection:
            summary = str(reflection.get("summary") or "")
            tags = list(reflection.get("tags") or [])
            note = (
                summary
                + (
                    "\n\nWORKED: " + reflection.get("what_worked", "")
                    if reflection.get("what_worked")
                    else ""
                )
                + (
                    "\nFAILED: " + reflection.get("what_failed", "")
                    if reflection.get("what_failed")
                    else ""
                )
            )
            reflection_id = journal.insert_reflection(
                trade_id=int(closed_row["id"]),
                signal_id=closed_row.get("signal_id"),
                ticker=ticker,
                exchange=exchange,
                pnl=closed_row.get("realized_pnl"),
                pnl_pct=closed_row.get("realized_pnl_pct"),
                tags=tags,
                note_text=note,
            )
            try:
                index_text(
                    journal,
                    ref_kind="reflection",
                    ref_id=str(reflection_id),
                    text=summary or note,
                    embedder=embedder,
                )
            except Exception:
                # Indexing must never break the close path.
                pass
    except Exception:
        # Reflector failure must not undo the close — the trade IS closed.
        reflection_id = None

    if notify:
        try:
            send_trade_closed(
                cfg,
                symbol=ticker,
                side=side,
                qty=qty,
                avg_open=float(closed_row.get("avg_open_price") or 0.0),
                avg_close=avg_close,
                pnl=float(closed_row.get("realized_pnl") or 0.0),
                pnl_pct=float(closed_row.get("realized_pnl_pct") or 0.0),
                closed_reason=closed_reason,
                horizon=closed_row.get("horizon"),
                trade_id=int(closed_row["id"]),
                reflection_summary=summary or None,
                reflection_tags=tags or None,
            )
        except Exception:
            pass

    # reflection_id is optional; closing the trade is the important side effect.
    return reflection_id if reflection_id is not None else 0


def stop_take_exit_reason(trade_row: dict[str, Any], last: float) -> Optional[str]:
    """Return ``stop`` / ``take_profit`` when price crosses absolute levels."""
    side = str(trade_row.get("side") or "")
    sp = trade_row.get("stop_price")
    tp = trade_row.get("take_profit_price")
    try:
        if side == "buy":
            if sp is not None and last <= float(sp):
                return "stop"
            if tp is not None and last >= float(tp):
                return "take_profit"
        elif side == "sell":
            if sp is not None and last >= float(sp):
                return "stop"
            if tp is not None and last <= float(tp):
                return "take_profit"
    except (TypeError, ValueError):
        return None
    return None


_HORIZON_DAYS: dict[str, int] = {
    "intraday": 1,
    "swing":    7,
    "position": 60,
}


def horizon_expired(opened_at_iso: str, horizon: str | None) -> bool:
    """Return True iff a trade opened at ``opened_at_iso`` has lived past
    its declared horizon. Unknown / empty horizons fall through to the
    longest bucket so we never auto-close something we don't understand.
    """
    if not opened_at_iso:
        return False
    h = (horizon or "").strip().lower()
    days = _HORIZON_DAYS.get(h, _HORIZON_DAYS["position"])
    try:
        opened = datetime.fromisoformat(opened_at_iso)
    except ValueError:
        return False
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - opened >= timedelta(days=days)
