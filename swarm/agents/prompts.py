"""Prompt builders for each agent role.

Kept in one place so prompt iteration is friction-free. Every prompt is
**purely a function of structured context** — the orchestrator passes
the exact same dict to the bridge as ``extra={"context": ...}``, and
the prompt body just renders it human-readable.

The stub bridge ignores the prompt and uses the context dict directly.
The SDK and CLI bridges feed the prompt to the LLM along with the JSON
schema. That's why the wording emphasises "JSON only, no prose" — both
real backends parse the response back into Pydantic.
"""

from __future__ import annotations

import json
from typing import Any


def _ctx_block(ctx: dict[str, Any]) -> str:
    """Pretty-print the context dict for inclusion in the prompt."""
    return json.dumps(ctx, indent=2, default=str)


def scout(ctx: dict) -> str:
    return (
        "Decide whether the supplied ticker is worth a deep analyst pass right now. "
        "Look at recent bars (price/volume), news velocity and sentiment, discovery "
        "hype signals (e.g. Reddit mentions), and any prior reflections. Return JSON only matching the schema.\n\n"
        f"Context:\n{_ctx_block(ctx)}"
    )


def analyst(ctx: dict) -> str:
    return (
        "You are a research analyst. Produce a compact thesis for the supplied "
        "ticker using the bars, news headlines, news sentiment/velocity, discovery hype signals, "
        "and base-rate stats provided. "
        "Avoid speculation beyond what the data supports. Use side='watch' only when "
        "there is no actionable setup; otherwise propose buy/sell with a reasonable "
        "stop_price and target_price (even if confidence is modest). Return JSON only matching the schema.\n\n"
        f"Context:\n{_ctx_block(ctx)}"
    )


def critic(ctx: dict) -> str:
    return (
        "You are a skeptical reviewer of the analyst output. Your job is to use "
        "the supplied historical stats and similar prior reflections to adjust "
        "confidence (delta in [-1, 1]). You MUST cite at least one similar prior "
        "or one stat row in 'similar_priors' if any are provided. Return JSON only.\n\n"
        f"Context:\n{_ctx_block(ctx)}"
    )


def risk(ctx: dict, policy: dict) -> str:
    return (
        "You are the risk gate. Apply the policy rules and current portfolio "
        "state to decide if the analyst+critic suggestion should be sent to "
        "the user. If "
        "``curator_warnings`` is non-empty, those are keyword hits on recent "
        "headlines — treat them as serious red flags and usually accept=false. "
        "If ``features.pump_dump_risk`` is true, treat it as a major red flag unless "
        "the thesis explicitly addresses it (e.g. quick trade with tight stop). "
        "Do NOT block solely because stats like ``stats.signals_today`` are high or because "
        "``stats.winrate_by_horizon`` is empty — treat that as 'cold start' and proceed using "
        "the concrete market/news evidence instead. "
        "If you set accepted=true AND analyst.side is buy/sell, you MUST also return "
        "a non-null suggested_qty. Size it using policy.max_position_pct and stats.latest_equity "
        "(fallback to stats.latest_cash) divided by a reasonable reference price "
        "(prefer features.quote_last else features.last_close). "
        "Return JSON only.\n\n"
        f"Policy:\n{_ctx_block(policy)}\n\nContext:\n{_ctx_block(ctx)}"
    )


def reflector(ctx: dict) -> str:
    return (
        "Write a postmortem for the closed trade described below. Be specific. "
        "Tag with 3–6 short kebab-case tags that future runs can retrieve. "
        "Return JSON only.\n\n"
        f"Context:\n{_ctx_block(ctx)}"
    )


def pm(ctx: dict) -> str:
    return (
        "You are the portfolio manager. Your job is to maximize risk-adjusted profit "
        "using ONLY the provided context (candidates, open trades, account state, and "
        "features/news/bars embedded in candidate payloads). You may rotate: close "
        "a weaker existing trade to free capital/risk for a stronger new setup. "
        "Be disciplined: keep the action list short and executable (market orders), "
        "and always provide a one-line reason per action. Return JSON only.\n\n"
        f"Context:\n{_ctx_block(ctx)}"
    )
