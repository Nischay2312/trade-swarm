"""Offline deterministic bridge.

Looks at the structured ``context`` block the orchestrator puts in
``BridgeRequest.extra`` and emits plausible JSON for the requested role
without any LLM call. Quality is intentionally crude — it's not trying
to be smart, it's trying to **prove the loop works** end-to-end so we
can iterate on prompts, retrieval, and the schema with zero token spend
and zero network dependency.

The heuristics:

* **Scout**: interesting if there's recent news OR the 5-day return is
  > +/- 2%, otherwise pass.
* **Analyst**: side from sign of 5-day return, confidence from |return|
  capped at 0.75, horizon from holding-period heuristic. Bull/bear are
  templated from price + news.
* **Critic**: confidence_delta proportional to whether journal stats
  show good or bad win-rate at this horizon; cites top-1 reflection.
* **Risk**: accept if confidence >= cfg.risk.min_confidence and
  no open position on this symbol.
* **Reflector**: summarises the closed trade from the supplied context;
  tags by P&L sign and horizon.

Replace with the real Bridge any time — orchestrator behavior doesn't
change, only quality goes up.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from swarm.agents.bridge import BridgeRequest, BridgeResponse
from swarm.costs import estimate_tokens


@dataclass
class StubBridge:
    name: str = "stub"

    def call(self, req: BridgeRequest) -> BridgeResponse:
        t0 = time.time()
        ctx: dict[str, Any] = req.extra.get("context", {}) or {}

        if req.role == "scout":
            data = _scout(ctx)
        elif req.role == "analyst":
            data = _analyst(ctx)
        elif req.role == "critic":
            data = _critic(ctx)
        elif req.role == "risk":
            data = _risk(ctx, req.extra.get("policy", {}) or {})
        elif req.role == "reflector":
            data = _reflector(ctx)
        elif req.role == "pm":
            data = _pm(ctx)
        else:
            return BridgeResponse(
                ok=False,
                backend=self.name,
                error=f"stub: unknown role {req.role!r}",
                latency_ms=int((time.time() - t0) * 1000),
            )

        # Stubs are free, but we still report token estimates so the cost
        # dashboard shows how *much* a real backend would have processed.
        import json as _json
        tokens_in = estimate_tokens(req.prompt) + estimate_tokens(_json.dumps(req.schema))
        tokens_out = estimate_tokens(_json.dumps(data))
        return BridgeResponse(
            ok=True,
            data=data,
            backend=self.name,
            model="stub-heuristic",
            latency_ms=int((time.time() - t0) * 1000),
            cost_usd=0.0,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_estimated=True,
        )


# ---------------------------------------------------------------------------
# Per-role heuristics. Pure functions of the context dict so they're easy
# to test without spinning up the daemon.
# ---------------------------------------------------------------------------


def _ret_5d(ctx: dict) -> float:
    closes = [b.get("close") for b in (ctx.get("recent_bars") or [])]
    closes = [c for c in closes if isinstance(c, (int, float)) and c > 0]
    if len(closes) < 6:
        return 0.0
    return (closes[-1] - closes[-6]) / closes[-6]


def _news_count(ctx: dict) -> int:
    return len(ctx.get("recent_news") or [])


def _scout(ctx: dict) -> dict:
    r5 = _ret_5d(ctx)
    n = _news_count(ctx)
    hype = int(((ctx.get("features") or {}).get("discovery") or {}).get("mentions") or 0)
    sent = ((ctx.get("features") or {}).get("news_sentiment") or {}).get("score")
    sent = float(sent) if isinstance(sent, (int, float)) else 0.0
    interesting = abs(r5) > 0.02 or n >= 3 or hype >= 6 or abs(sent) >= 0.5
    if interesting:
        reason = []
        if abs(r5) > 0.02:
            reason.append(f"5d return {r5:+.1%}")
        if n >= 3:
            reason.append(f"{n} recent headlines")
        if hype >= 6:
            reason.append(f"social hype mentions={hype}")
        if abs(sent) >= 0.5:
            reason.append(f"news sentiment {sent:+.2f}")
        return {
            "interesting": True,
            "reason": "; ".join(reason),
            "rationale": "Notable price move and/or news flow warrants a closer look.",
        }
    return {
        "interesting": False,
        "reason": "no notable move or news",
        "rationale": "Quiet — pass to the next ticker to save analyst time.",
    }


def _analyst(ctx: dict) -> dict:
    r5 = _ret_5d(ctx)
    n = _news_count(ctx)
    last_close = None
    bars = ctx.get("recent_bars") or []
    if bars:
        last_close = bars[-1].get("close")
    side = "buy" if r5 > 0.005 else "sell" if r5 < -0.005 else "watch"
    confidence = min(0.75, abs(r5) * 5 + 0.25 * min(n, 5) / 5)
    horizon = "swing" if abs(r5) > 0.05 else "position"
    bull = (
        f"Up {r5:+.1%} over the last 5 sessions on {n} headlines"
        if r5 > 0
        else f"Mean-reversion candidate after {r5:+.1%} 5d drawdown"
    )
    bear = (
        "Move could be driven by short-term sentiment that fades"
        if r5 != 0
        else "No clear catalyst — quiet tape"
    )
    target = round(last_close * (1 + (0.04 if side == "buy" else -0.04)), 2) if last_close else None
    stop = round(last_close * (1 - (0.025 if side == "buy" else -0.025)), 2) if last_close else None
    return {
        "side": side,
        "thesis": (
            f"Heuristic stub: {ctx.get('symbol', {}).get('ticker', '?')} 5d {r5:+.2%}, "
            f"{n} recent headlines. Suggested {side} on {horizon} basis."
        ),
        "bull": bull,
        "bear": bear,
        "confidence": round(float(confidence), 2),
        "horizon": horizon,
        "target_price": target,
        "stop_price": stop,
        "rationale": "Deterministic stub — replace with the real bridge for nuance.",
    }


def _critic(ctx: dict) -> dict:
    stats = ctx.get("stats", {}) or {}
    horizon_stats = {row["horizon"]: row for row in (stats.get("winrate_by_horizon") or [])}
    similar = ctx.get("similar_reflections") or []

    horizon = ctx.get("analyst", {}).get("horizon")
    delta = 0.0
    if horizon and horizon in horizon_stats:
        h = horizon_stats[horizon]
        wins = int(h.get("wins") or 0)
        losses = int(h.get("losses") or 0)
        total = wins + losses
        if total >= 5:
            wr = wins / total
            delta = round((wr - 0.5) * 0.4, 2)  # bounded +/- 0.2

    citations = [
        s.get("text", "")[:160]
        for s in similar[:3]
    ]
    return {
        "confidence_delta": float(delta),
        "similar_priors": citations,
        "risks_repeating": [],
        "rationale": (
            "Critic stub — adjusts confidence using historical win rate at this horizon "
            "and surfaces nearest prior reflections."
        ),
    }


def _risk(ctx: dict, policy: dict) -> dict:
    analyst = ctx.get("analyst") or {}
    critic = ctx.get("critic") or {}
    confidence = float(analyst.get("confidence", 0.0)) + float(
        critic.get("confidence_delta", 0.0)
    )
    confidence = max(0.0, min(1.0, confidence))

    min_conf = float(policy.get("min_confidence", 0.6))
    open_for_symbol = bool(ctx.get("has_open_position", False))
    curator_hits = ctx.get("curator_warnings") or []

    reasons: list[str] = []
    accepted = True
    if confidence < min_conf:
        accepted = False
        reasons.append(f"confidence {confidence:.2f} < min {min_conf:.2f}")
    if open_for_symbol:
        accepted = False
        reasons.append("open position already exists for this symbol")
    if curator_hits:
        accepted = False
        reasons.append(
            "curator keyword hit on "
            f"{len(curator_hits)} headline(s)/summary snippet(s)"
        )

    suggested_qty = None
    if accepted:
        equity = ctx.get("stats", {}).get("latest_equity")
        last = (ctx.get("recent_bars") or [{}])[-1].get("close")
        max_pos_pct = float(policy.get("max_position_pct", 0.05))
        if equity and last:
            suggested_qty = round((equity * max_pos_pct) / last, 4)

    return {
        "accepted": accepted,
        "reasons": reasons or ["passes config rules"],
        "suggested_qty": suggested_qty,
        "rationale": (
            f"Risk stub: confidence {confidence:.2f}, min {min_conf:.2f}, "
            f"open_for_symbol={open_for_symbol}."
        ),
    }


def _reflector(ctx: dict) -> dict:
    trade = ctx.get("trade") or {}
    pnl = float(trade.get("realized_pnl") or 0.0)
    pnl_pct = float(trade.get("realized_pnl_pct") or 0.0)
    horizon = trade.get("horizon") or "unknown"
    won = pnl > 0
    tags = [
        f"horizon-{horizon}",
        "outcome-win" if won else "outcome-loss",
    ]
    if abs(pnl_pct) > 0.05:
        tags.append("large-move")
    summary = (
        f"Closed {trade.get('side', '?')} {trade.get('ticker', '?')} "
        f"for P&L {pnl:+.2f} ({pnl_pct:+.2%}) over a {horizon} horizon."
    )
    return {
        "summary": summary,
        "what_worked": "Position aligned with 5d trend." if won else "",
        "what_failed": "" if won else "Trend assumption did not hold; consider stop discipline.",
        "tags": tags,
        "confidence_after": 0.6 if won else 0.4,
        "rationale": "Reflector stub — schema-correct postmortem from trade row.",
    }


def _pm(ctx: dict) -> dict:
    """
    Deterministic portfolio-manager stub:
    - opens up to 1 new trade (highest confidence accepted candidate)
    - if max_positions would be exceeded, closes the oldest open trade first
    """
    candidates = ctx.get("candidates") or []
    open_trades = ctx.get("open_trades") or []
    limits = ctx.get("limits") or {}
    max_pos = int(limits.get("max_positions") or 6)
    max_actions = int(limits.get("max_actions") or 3)

    # Pick best accepted candidate by (confidence, recency not tracked here).
    best = None
    best_score = -1.0
    for c in candidates:
        risk = (c.get("risk") or {}) if isinstance(c, dict) else {}
        analyst = (c.get("analyst") or {}) if isinstance(c, dict) else {}
        if not risk or not risk.get("accepted"):
            continue
        conf = float(analyst.get("confidence") or 0.0)
        if conf > best_score:
            best_score = conf
            best = c

    actions: list[dict] = []
    if best is None:
        return {
            "actions": [],
            "rationale": "PM stub: no accepted candidates to act on.",
        }

    # Close if we need a slot.
    if len(open_trades) >= max_pos and open_trades:
        t0 = open_trades[0]
        actions.append(
            {
                "action": "close",
                "ticker": str(t0.get("ticker") or ""),
                "trade_id": int(t0.get("id") or 0) or None,
                "qty": float(t0.get("qty") or 0.0) or None,
                "reason": "Free slot for higher-confidence opportunity.",
            }
        )

    # Open the best candidate using its suggested qty (or a small fallback).
    sym = (best.get("symbol") or {}) if isinstance(best, dict) else {}
    analyst = best.get("analyst") or {}
    risk = best.get("risk") or {}
    side = analyst.get("side")
    qty = risk.get("suggested_qty") or 1.0
    sig = best.get("signal_id")
    if side in ("buy", "sell"):
        actions.append(
            {
                "action": "open",
                "ticker": str(sym.get("ticker") or ""),
                "side": str(side),
                "qty": float(qty),
                "signal_id": int(sig) if isinstance(sig, int) else None,
                "reason": f"Highest confidence accepted candidate ({best_score:.2f}).",
            }
        )

    actions = actions[: max(0, max_actions)]
    return {
        "actions": actions,
        "rationale": "PM stub: rotate into the highest-confidence accepted setup.",
    }
