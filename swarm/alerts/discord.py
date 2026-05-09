"""Discord webhook alerts.

The older project in ``G:\\Investing\\alpha_starter`` uses ``discord.py``
and slash commands. For this daemon, webhooks are the cleaner path:

* no bot token to keep online,
* no gateway connection,
* no event loop inside the scheduler,
* one HTTP POST per alert.

If you later want interactive Discord commands (approve/reject trades
from Discord), that should be a separate bot process. The daemon should
keep using webhooks for outbound notifications.
"""

from __future__ import annotations

import os
from typing import Any, Optional

import httpx

from swarm.config import Config


class AlertError(Exception):
    """Raised only for explicit alert-test failures.

    Runtime signal alerts are best-effort and should not crash the trading
    loop. Test commands, however, should surface failures to the user.
    """


def _webhook_url(cfg: Config) -> Optional[str]:
    return os.environ.get(cfg.alerts.discord_webhook_env) or None


def _mention(cfg: Config) -> str:
    user_id = os.environ.get(cfg.alerts.discord_mention_user_id_env, "").strip()
    return f"<@{user_id}> " if user_id else ""


def _post_webhook(cfg: Config, payload: dict[str, Any], *, raise_on_error: bool) -> bool:
    if not cfg.alerts.enabled or cfg.alerts.provider == "none":
        return False
    if cfg.alerts.provider != "discord":
        return False

    url = _webhook_url(cfg)
    if not url:
        if raise_on_error:
            raise AlertError(
                f"{cfg.alerts.discord_webhook_env} is not set. "
                "Create a Discord channel webhook and put the URL in .env."
            )
        return False

    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, json=payload)
            resp.raise_for_status()
        return True
    except Exception as e:  # noqa: BLE001
        if raise_on_error:
            raise AlertError(f"Discord webhook failed: {e}") from e
        return False


def send_test_alert(cfg: Config) -> bool:
    """Send a small smoke-test message to Discord."""

    payload = {
        "username": cfg.alerts.discord_username,
        "content": _mention(cfg) + "trading-swarm Discord alert test",
        "embeds": [
            {
                "title": "trading-swarm alert test",
                "description": "Webhook notifications are configured correctly.",
                "color": 0x5865F2,
            }
        ],
    }
    return _post_webhook(cfg, payload, raise_on_error=True)


def send_signal_alert(
    cfg: Config,
    *,
    symbol: str,
    result: dict[str, Any],
) -> bool:
    """Send an accepted/rejected signal to Discord.

    Called by the orchestrator after a signal is persisted. Best-effort:
    missing webhook / network errors return False and never break the
    trading loop.
    """

    risk = result.get("risk") or {}
    accepted = bool(risk.get("accepted"))
    if cfg.alerts.accepted_only and not accepted:
        return False

    analyst = result.get("analyst") or {}
    critic = result.get("critic") or {}

    side = str(analyst.get("side", "watch")).upper()
    # Reduce Discord noise: in "accepted_only" mode, don't spam WATCH-only signals.
    # Trade opens/closes have their own dedicated alerts.
    if cfg.alerts.accepted_only and side == "WATCH":
        return False
    # Further reduce noise: "accepted" != "executed".
    # Only emit signal alerts when this pipeline actually opened a trade.
    # (In portfolio-manager mode, trade opens are notified via send_trade_opened.)
    if cfg.alerts.accepted_only and accepted and not result.get("trade_id"):
        return False
    confidence = float(analyst.get("confidence") or 0.0)
    horizon = str(analyst.get("horizon") or "?")
    title_prefix = "ACCEPTED" if accepted else "BLOCKED"

    color = 0x2ECC71 if accepted else 0xE67E22
    reasons = risk.get("reasons") or []
    suggested_qty = risk.get("suggested_qty")

    fields: list[dict[str, Any]] = [
        {
            "name": "Action",
            "value": f"{side} | confidence {confidence:.2f} | horizon {horizon}",
            "inline": False,
        },
        {
            "name": "Thesis",
            "value": _truncate(str(analyst.get("thesis") or "No thesis"), 900),
            "inline": False,
        },
        {
            "name": "Bull",
            "value": _truncate(str(analyst.get("bull") or "-"), 500),
            "inline": True,
        },
        {
            "name": "Bear",
            "value": _truncate(str(analyst.get("bear") or "-"), 500),
            "inline": True,
        },
        {
            "name": "Critic",
            "value": f"confidence delta {float(critic.get('confidence_delta') or 0.0):+.2f}",
            "inline": True,
        },
        {
            "name": "Risk",
            "value": _truncate("; ".join(str(x) for x in reasons) or "passes config rules", 900),
            "inline": False,
        },
    ]
    if suggested_qty:
        fields.append(
            {
                "name": "Suggested paper qty",
                "value": str(suggested_qty),
                "inline": True,
            }
        )

    payload = {
        "username": cfg.alerts.discord_username,
        "content": _mention(cfg) if accepted else "",
        "embeds": [
            {
                "title": f"{title_prefix} signal: {symbol}",
                "description": (
                    f"signal_id={result.get('signal_id')} "
                    f"trade_id={result.get('trade_id')}"
                ),
                "color": color,
                "fields": fields,
            }
        ],
    }
    return _post_webhook(cfg, payload, raise_on_error=False)


def send_trade_opened(
    cfg: Config,
    *,
    symbol: str,
    side: str,
    qty: float,
    avg_price: float,
    horizon: str | None,
    signal_id: int | None,
    trade_id: int | None,
) -> bool:
    """Notify when the daemon auto-opens a paper trade. Best-effort."""

    payload = {
        "username": cfg.alerts.discord_username,
        "content": _mention(cfg),
        "embeds": [
            {
                "title": f"Trade opened: {side.upper()} {qty:g} {symbol}",
                "description": (
                    f"avg {avg_price:,.4f} | horizon {horizon or '?'}\n"
                    f"signal_id={signal_id} trade_id={trade_id}"
                ),
                "color": 0x3498DB,
            }
        ],
    }
    return _post_webhook(cfg, payload, raise_on_error=False)


def send_trade_closed(
    cfg: Config,
    *,
    symbol: str,
    side: str,
    qty: float,
    avg_open: float,
    avg_close: float,
    pnl: float,
    pnl_pct: float,
    closed_reason: str,
    horizon: str | None,
    trade_id: int,
    reflection_summary: str | None = None,
    reflection_tags: list[str] | None = None,
) -> bool:
    """Notify when a trade closes (auto via horizon, or manual). Includes
    realized P&L and, when available, the Reflector's postmortem so the
    user gets the full story in one Discord embed."""

    win = pnl > 0
    color = 0x2ECC71 if win else 0xE74C3C
    fields: list[dict[str, Any]] = [
        {
            "name": "P&L",
            "value": f"{pnl:+,.2f} ({pnl_pct:+.2%})",
            "inline": True,
        },
        {
            "name": "Open / Close",
            "value": f"{avg_open:,.4f} → {avg_close:,.4f}",
            "inline": True,
        },
        {
            "name": "Reason",
            "value": closed_reason,
            "inline": True,
        },
    ]
    if reflection_summary:
        fields.append(
            {
                "name": "Reflection",
                "value": _truncate(reflection_summary, 900),
                "inline": False,
            }
        )
    if reflection_tags:
        fields.append(
            {
                "name": "Tags",
                "value": ", ".join(str(t) for t in reflection_tags[:8]),
                "inline": False,
            }
        )

    payload = {
        "username": cfg.alerts.discord_username,
        "content": _mention(cfg),
        "embeds": [
            {
                "title": f"Trade closed: {side.upper()} {qty:g} {symbol}",
                "description": (
                    f"horizon {horizon or '?'} | trade_id={trade_id}"
                ),
                "color": color,
                "fields": fields,
            }
        ],
    }
    return _post_webhook(cfg, payload, raise_on_error=False)


def send_reflection_alert(
    cfg: Config,
    *,
    symbol: str | None,
    summary: str,
    tags: list[str] | None = None,
    reflection_id: int | None = None,
) -> bool:
    """Notify when a standalone reflection is filed (e.g. via `swarm reflect`).
    Trade-close alerts already include the reflection inline; this is for
    the manual case so nothing slips by silently."""

    payload = {
        "username": cfg.alerts.discord_username,
        "embeds": [
            {
                "title": f"Reflection #{reflection_id or '?'}"
                + (f" — {symbol}" if symbol else ""),
                "description": _truncate(summary, 1800),
                "color": 0x9B59B6,
                "fields": (
                    [{"name": "Tags", "value": ", ".join(tags[:8]), "inline": False}]
                    if tags
                    else []
                ),
            }
        ],
    }
    return _post_webhook(cfg, payload, raise_on_error=False)


def _truncate(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 3)] + "..."
