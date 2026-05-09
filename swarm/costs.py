"""Token + cost estimation for LLM calls.

Token counts are *estimated* from character length (≈1 token per 4 chars)
unless the bridge can return real usage data — Cursor's local SDK does not
currently expose per-call token usage, so this is a rough but consistent
proxy. The pricing table maps Cursor model IDs to public per-million-token
list prices for the underlying providers; these are estimates and the
actual bill on your Cursor plan may differ. The point is to give you
*relative* spend visibility ("Composer is cheap; Opus is not") without
blowing up if a model isn't in the table.

Update ``PRICING`` whenever you onboard a new model or providers change
their list price. Anything missing falls back to ``DEFAULT_RATE``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Rate:
    in_per_million: float
    out_per_million: float

    def cost(self, tokens_in: int, tokens_out: int) -> float:
        return (
            (tokens_in / 1_000_000.0) * self.in_per_million
            + (tokens_out / 1_000_000.0) * self.out_per_million
        )


DEFAULT_RATE = Rate(in_per_million=1.00, out_per_million=5.00)

# USD per 1M tokens — list prices for the underlying provider model. Cursor's
# actual billing on a paid plan typically tracks these but bundles features.
# Treat these as best-effort estimates, not gospel.
PRICING: dict[str, Rate] = {
    # Cursor in-house composer family (cheap, fast)
    "composer-2-fast":  Rate(0.50, 1.50),
    "composer-2":       Rate(0.50, 1.50),
    "composer-1.5":     Rate(0.50, 1.50),
    "composer-1":       Rate(0.50, 1.50),
    # Anthropic
    "claude-haiku-4-5": Rate(0.80, 4.00),
    "claude-sonnet-4":  Rate(3.00, 15.00),
    "claude-sonnet-4-5": Rate(3.00, 15.00),
    "claude-sonnet-4-6": Rate(3.00, 15.00),
    "claude-4.6-sonnet": Rate(3.00, 15.00),
    "claude-4.6-opus":  Rate(15.00, 75.00),
    "claude-4.6-opus-high-thinking": Rate(15.00, 75.00),
    "claude-opus-4-5":  Rate(15.00, 75.00),
    "claude-opus-4-6":  Rate(15.00, 75.00),
    "claude-opus-4-7":  Rate(15.00, 75.00),
    "claude-opus-4-7-thinking-xhigh": Rate(15.00, 75.00),
    # OpenAI / GPT-5 family
    "gpt-5-mini":       Rate(0.25, 2.00),
    "gpt-5.1":          Rate(1.50, 8.00),
    "gpt-5.2":          Rate(1.50, 8.00),
    "gpt-5.3-codex":    Rate(1.25, 10.00),
    "gpt-5.4":          Rate(2.50, 10.00),
    "gpt-5.4-medium":   Rate(2.50, 10.00),
    "gpt-5.5":          Rate(5.00, 15.00),
    "gpt-5.5-medium":   Rate(5.00, 15.00),
    # Google
    "gemini-2.5-flash": Rate(0.10, 0.40),
    "gemini-3-flash":   Rate(0.10, 0.40),
    "gemini-3.1-pro":   Rate(1.25, 10.00),
    # xAI / others
    "grok-4.3":         Rate(3.00, 15.00),
    "kimi-k2.5":        Rate(0.50, 2.00),
    # Stub backend → free
    "stub":             Rate(0.0, 0.0),
}


def rate_for(model: Optional[str]) -> Rate:
    if not model:
        return DEFAULT_RATE
    if model in PRICING:
        return PRICING[model]
    # Try a coarse prefix match so e.g. "claude-sonnet-4-7" still maps to
    # something sane even if we forgot to add it explicitly.
    lower = model.lower()
    for key, rate in PRICING.items():
        if lower.startswith(key.lower()):
            return rate
    return DEFAULT_RATE


def estimate_tokens(text: str | None) -> int:
    """Rough char→token heuristic. ~4 chars per token works well for
    English+code mix; off by 10–20% but stable, which is what matters
    for relative cost comparisons."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def estimate_cost(
    model: Optional[str], tokens_in: int, tokens_out: int
) -> float:
    return rate_for(model).cost(tokens_in, tokens_out)
