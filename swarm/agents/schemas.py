"""Pydantic I/O contracts for every agent role.

The orchestrator validates each agent's output against the matching
schema. Output that doesn't validate is logged to ``agent_runs`` with
``status = 'invalid_json'`` and the orchestrator either retries (once)
or skips the stage cleanly. This is the single most important
guard-rail in the system — it's what stops a hallucinated reply from
producing a paper trade.

Add fields freely; agents see the JSON Schema generated from these
classes and are prompted to fill them in.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, ValidationError


# Re-exported so callers don't have to import pydantic directly.
__all__ = [
    "AgentRole",
    "BaseAgentOutput",
    "ScoutOutput",
    "AnalystOutput",
    "CriticOutput",
    "RiskOutput",
    "PortfolioManagerOutput",
    "ReflectionOutput",
    "OUTPUT_SCHEMAS",
    "ValidationError",
]


AgentRole = Literal[
    "scout",
    "analyst",
    "critic",
    "risk",
    "pm",
    "reflector",
    "curator",
]


class BaseAgentOutput(BaseModel):
    """Every agent must explain itself in one or two sentences."""

    rationale: str = Field(..., description="One- or two-sentence explanation")


# ---------------------------------------------------------------------------
# Scout — fast filter. "Is this ticker even worth a deep look right now?"
# ---------------------------------------------------------------------------


class ScoutOutput(BaseAgentOutput):
    interesting: bool = Field(..., description="Should the analyst look closer?")
    reason: str = Field(
        ...,
        description="One-line reason — news catalyst, unusual move, etc.",
    )


# ---------------------------------------------------------------------------
# Analyst — full thesis with bull/bear/confidence/horizon.
# ---------------------------------------------------------------------------


class AnalystOutput(BaseAgentOutput):
    side: Literal["buy", "sell", "watch"] = Field(
        ..., description="buy / sell / watch (no action)"
    )
    thesis: str = Field(..., description="Compact thesis, 2–4 sentences")
    bull: str = Field(..., description="Strongest bull point")
    bear: str = Field(..., description="Strongest bear point")
    confidence: float = Field(..., ge=0.0, le=1.0)
    horizon: Literal["intraday", "swing", "position"] = Field(
        ..., description="Trade horizon"
    )
    target_price: Optional[float] = None
    stop_price: Optional[float] = None


# ---------------------------------------------------------------------------
# Critic — challenges the analyst by retrieving similar past situations
# from the journal. Required to cite at least one prior reflection or
# stat — that's how memory becomes a real input, not decoration.
# ---------------------------------------------------------------------------


class CriticOutput(BaseAgentOutput):
    confidence_delta: float = Field(
        ...,
        ge=-1.0,
        le=1.0,
        description="How to adjust analyst confidence (+/-)",
    )
    similar_priors: list[str] = Field(
        default_factory=list,
        description="Short summaries of relevant prior trades / reflections",
    )
    risks_repeating: list[str] = Field(
        default_factory=list,
        description="Past mistakes this setup looks like",
    )


# ---------------------------------------------------------------------------
# Risk — gates on portfolio + config rules. Last stop before alert/order.
# ---------------------------------------------------------------------------


class RiskOutput(BaseAgentOutput):
    accepted: bool = Field(..., description="Pass or block this signal")
    reasons: list[str] = Field(
        default_factory=list, description="Plain-language reasons"
    )
    suggested_qty: Optional[float] = Field(
        default=None, description="Position size if accepted"
    )


# ---------------------------------------------------------------------------
# Portfolio manager (PM) — portfolio-level rotation + sizing.
# ---------------------------------------------------------------------------


class PortfolioAction(BaseModel):
    action: Literal["open", "close", "hold"] = Field(
        ..., description="open/close/hold"
    )
    ticker: str = Field(..., description="Ticker symbol, e.g. AAPL")
    side: Optional[Literal["buy", "sell"]] = Field(
        default=None, description="For open: buy/sell"
    )
    qty: Optional[float] = Field(default=None, description="For open/close: shares")
    signal_id: Optional[int] = Field(
        default=None,
        description="For open: link back to signals.id from earlier pipeline",
    )
    trade_id: Optional[int] = Field(
        default=None,
        description="For close: link back to trades.id (preferred over ticker)",
    )
    reason: str = Field(..., description="One-line reason for the action")


class PortfolioManagerOutput(BaseAgentOutput):
    actions: list[PortfolioAction] = Field(
        default_factory=list,
        description="Ordered list of actions the executor should apply",
    )


# ---------------------------------------------------------------------------
# Reflector — postmortem after a trade closes. Tags get used by Curator.
# ---------------------------------------------------------------------------


class ReflectionOutput(BaseAgentOutput):
    summary: str = Field(..., description="What happened, in one paragraph")
    what_worked: str = Field(default="", description="What worked")
    what_failed: str = Field(default="", description="What failed")
    tags: list[str] = Field(
        default_factory=list,
        description=(
            "Short, kebab-case tags. Examples: pre-earnings-buy, "
            "biotech-binary, sentiment-driven, fed-week, low-volume-stop"
        ),
    )
    confidence_after: float = Field(
        ..., ge=0.0, le=1.0,
        description="How much we'd trust this setup again, 0..1",
    )


# ---------------------------------------------------------------------------
# Registry — orchestrator looks roles up here.
# ---------------------------------------------------------------------------


OUTPUT_SCHEMAS: dict[str, type[BaseModel]] = {
    "scout": ScoutOutput,
    "analyst": AnalystOutput,
    "critic": CriticOutput,
    "risk": RiskOutput,
    "pm": PortfolioManagerOutput,
    "reflector": ReflectionOutput,
}
