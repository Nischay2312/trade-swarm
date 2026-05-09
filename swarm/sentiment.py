"""Cheap deterministic sentiment + hype helpers.

This is NOT "NLP". It's a small lexicon-based scorer intended to give the
LLM a numeric signal (and to be testable/reproducible offline).
"""

from __future__ import annotations

import re
from dataclasses import dataclass


_WORD = re.compile(r"[a-zA-Z][a-zA-Z\-']+")

# Small finance-ish lexicon. Keep intentionally tiny & conservative.
_POS = {
    "beat",
    "beats",
    "surge",
    "surges",
    "soar",
    "soars",
    "rally",
    "rallies",
    "upgrade",
    "upgrades",
    "outperform",
    "strong",
    "record",
    "growth",
    "profit",
    "profits",
    "buyback",
    "guidance-raise",
    "raised",
    "raises",
    "bullish",
}
_NEG = {
    "miss",
    "misses",
    "plunge",
    "plunges",
    "crash",
    "crashes",
    "downgrade",
    "downgrades",
    "lawsuit",
    "fraud",
    "sec",
    "probe",
    "investigation",
    "weak",
    "cut",
    "cuts",
    "warn",
    "warning",
    "bearish",
    "bankrupt",
    "chapter",
}


@dataclass(frozen=True)
class SentimentSummary:
    score: float  # [-1, 1] roughly
    pos_hits: int
    neg_hits: int
    headlines: int


def score_text(text: str) -> tuple[int, int]:
    if not text:
        return (0, 0)
    words = [w.group(0).lower() for w in _WORD.finditer(text)]
    pos = sum(1 for w in words if w in _POS)
    neg = sum(1 for w in words if w in _NEG)
    return pos, neg


def summarize_headlines(headlines: list[str]) -> SentimentSummary:
    pos = 0
    neg = 0
    for h in headlines:
        p, n = score_text(h)
        pos += p
        neg += n
    denom = max(1, pos + neg)
    score = (pos - neg) / denom
    # Bound to [-1, 1]
    if score > 1:
        score = 1.0
    if score < -1:
        score = -1.0
    return SentimentSummary(score=float(score), pos_hits=int(pos), neg_hits=int(neg), headlines=len(headlines))

