"""Discord slash-command bot.

This is a *separate* process from the daemon. It lets the user query and
drive the trading-swarm from Discord:

* ``/status``       account + open positions + signals today
* ``/signals``      recent signals (most-recent-first)
* ``/tick``         run one analysis tick on demand for any ticker
* ``/agents``       agent_runs activity (role, backend, calls, errors)
* ``/cost``         tokens + cost by model / day
* ``/reflections``  recent reflector postmortems
* ``/paper-buy``    submit a market BUY against the paper broker
* ``/feedback``      append a line to the maintainer inbox (bundled with logs)
* ``/news``        cached headlines for a ticker (optional live Finnhub refresh)
* ``/time``         current UTC time (optional IANA timezone)
* ``/model``        swarm LLM bridge model/backend (not the Cursor maintainer agent)
* ``/help``         lists the above

Design notes:

* The daemon talks to Discord via a one-way **webhook** for outbound
  alerts; this bot is a separate, optional process that opens a
  long-lived gateway connection. Both can run at the same time —
  SQLite (WAL mode) handles concurrent readers + the journal's lock
  serialises writes per process.
* Long commands (`/tick`, `/paper-*`) defer the interaction so the
  3-second response window doesn't expire while we're calling the LLM
  or hitting yfinance.
* An optional ``DISCORD_GUILD_ID`` makes slash-command registration
  *instant* in that one server (global registration takes ~1 hour to
  propagate). For a personal bot, you almost always want the guild path.
* An optional ``DISCORD_ALLOWED_USERS`` (comma-separated user ids) gates
  trade-altering commands so a misclick from the wrong user can't drain
  the paper account.
* Optional **boot channel message** — set ``DISCORD_ON_READY_MESSAGE`` in ``.env``
  (or the env named by ``[alerts].discord_on_ready_message_env``) to post **once**
  when the bot first connects; uses the same channel as ``swarm notify`` (optional
  ``DISCORD_MENTION_USER_ID`` prefix).

Setup (also documented in the README):
1. Create an application at https://discord.com/developers/applications
2. Add a bot, copy the token, set ``DISCORD_BOT_TOKEN`` in ``.env``.
3. Invite the bot to your server with the ``applications.commands`` scope.
4. Run ``python -m swarm discord``.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import uuid
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# ``discord.py`` is an optional dep — only required when the user actually
# starts the bot. Importing it lazily means the rest of the package still
# works on a machine without it.
try:
    import discord
    from discord import app_commands
except ImportError as e:  # pragma: no cover - import-time only
    raise ImportError(
        "discord.py is required for the bot. Install with `pip install discord.py>=2.4`."
    ) from e

from swarm.alerts.discord_bot_notify import _normalize_discord_id
from swarm import config as cfg_module
from swarm.config import Config, REPO_ROOT
from swarm.agents import build_bridge
from swarm.agents.orchestrator import analyze
from swarm.core import Order, OrderType, Side, Symbol
from swarm.execution_guards import execution_block_reason
from swarm.maintainer import append_feedback
from swarm.providers import build_broker, build_market_data, build_news
from swarm.storage import Journal
from swarm.storage.embeddings import build_embedder
from swarm.storage.stats import (
    agent_activity,
    max_drawdown,
    summary as stats_summary,
)


log = logging.getLogger("swarm.discord_bot")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _truncate(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 3)] + "..."


# Operator test phrase for Discord ``/feedback`` — see maintainer inbox + regression tests.
_HEHE_BOIII_RE = re.compile(r"hehe\s*boiii", re.IGNORECASE)
_MANAS_SMART_BOY_RE = re.compile(r"manas\s+is\s+a\s+smart\s+boy", re.IGNORECASE)
_MANAS_GOOD_BOY_RE = re.compile(r"manas\s+is\s+a\s+good\s+boy", re.IGNORECASE)
_MODEL_ID_QUESTION_RE = re.compile(
    r"(what\s+is\s+your\s+model(\s+id)?|your\s+model\s+id)",
    re.IGNORECASE,
)


def feedback_includes_hehe_boiii_ack_phrase(message: str) -> bool:
    """True when feedback text asks for / deserves the meme reply (slack spacing / quotes OK)."""
    return bool(_HEHE_BOIII_RE.search(message.strip()))


def feedback_includes_manas_smart_boy_ack_phrase(message: str) -> bool:
    """True when feedback asks the bot to send the operator-visible compliment phrase."""
    return bool(_MANAS_SMART_BOY_RE.search(message.strip()))


def feedback_includes_manas_good_boy_ack_phrase(message: str) -> bool:
    """True when feedback asks for the 'good boy' public ping (same family as smart-boy ack)."""
    return bool(_MANAS_GOOD_BOY_RE.search(message.strip()))


def feedback_asks_for_model_id_on_discord(message: str) -> bool:
    """True when feedback asks what model the bot / agent is (answer via `/model` + bridge fields)."""
    return bool(_MODEL_ID_QUESTION_RE.search(message.strip()))


def format_model_slash_reply(cfg: Config) -> str:
    """Build `/model` body: swarm agents bridge — not the Cursor IDE maintainer runtime."""
    a = cfg.agents
    return (
        "This **Discord bot** is not the Cursor IDE **maintainer** agent; it has no access "
        "to that session's model id.\n\n"
        f"**Swarm LLM bridge** (`daemon`, `/tick`, agent roles): **backend** `{a.backend}` · "
        f"**model** `{a.model}`\n"
        f"**Embeddings:** `{a.embedding_model}` (dim {a.embedding_dim})\n\n"
        "Override in `config.toml` under `[agents]`; restart **`swarm serve`** (or the Discord "
        "child) after changes."
    )


def format_time_slash_reply(
    *,
    utc_now: datetime,
    tz_name: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Build `/time` reply body. Returns (message, error).

    If ``tz_name`` is set but invalid, ``error`` is a short user-facing string and
    ``message`` should be ignored.
    """

    if utc_now.tzinfo is None:
        utc_now = utc_now.replace(tzinfo=timezone.utc)
    else:
        utc_now = utc_now.astimezone(timezone.utc)
    lines = [f"**UTC:** `{utc_now.isoformat(timespec='seconds')}`"]
    if not (tz_name or "").strip():
        return "\n".join(lines), None
    key = tz_name.strip()
    try:
        zi = ZoneInfo(key)
    except Exception:
        return "", f"Unknown timezone `{key}`. Use an IANA name like `America/New_York`."
    local = utc_now.astimezone(zi)
    lines.append(f"**{key}:** `{local.isoformat(timespec='seconds')}`")
    return "\n".join(lines), None


def _feedback_rel_display(path: os.PathLike[str] | str) -> str:
    """Short path for Discord (repo-relative when under ``REPO_ROOT``)."""
    p = Path(path)
    try:
        return str(p.resolve().relative_to(REPO_ROOT.resolve()))
    except ValueError:
        return str(p)


def on_ready_channel_message_payload(
    cfg: Config,
) -> tuple[str, int, int | None] | None:
    """If ``discord_on_ready_message_env`` is non-empty and notify channel id is set, return payload for one channel.send."""
    msg_env = cfg.alerts.discord_on_ready_message_env or "DISCORD_ON_READY_MESSAGE"
    text = os.environ.get(msg_env, "").strip()
    if not text:
        return None
    ch_key = cfg.alerts.discord_notify_channel_env
    ch_raw = _normalize_discord_id(os.environ.get(ch_key, ""))
    if not ch_raw or not ch_raw.isdigit():
        return None
    uid_raw = _normalize_discord_id(
        os.environ.get(cfg.alerts.discord_mention_user_id_env, "")
    )
    mention: int | None = int(uid_raw) if uid_raw and uid_raw.isdigit() else None
    prefix = f"<@{mention}> " if mention is not None else ""
    content = (prefix + text)[:2000]
    return (content, int(ch_raw), mention)


def _allowed_user_ids(env_name: str) -> set[int]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return set()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def _resolve_symbol(ticker: str, watchlist: list[Symbol]) -> Symbol:
    for s in watchlist:
        if s.ticker.lower() == ticker.lower():
            return s
    return Symbol(ticker=ticker.upper())


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------


class SwarmBot(discord.Client):
    """Single-purpose client. Slash commands live in a CommandTree and are
    registered against a specific guild for instant availability when
    ``DISCORD_GUILD_ID`` is set, falling back to global commands otherwise.

    Heavy commands (``/tick``, ``/paper-*``) are dispatched to a worker
    thread via ``asyncio.to_thread`` so they don't block the gateway
    heartbeat.
    """

    def __init__(self, cfg) -> None:
        intents = discord.Intents.default()
        # Slash commands don't need message content; keep the surface small.
        super().__init__(intents=intents)
        self.cfg = cfg
        self.tree = app_commands.CommandTree(self)
        self.allowed_users = _allowed_user_ids(
            cfg.alerts.discord_bot_allowed_users_env
        )
        self.guild_id = self._read_guild_id()
        self._on_ready_channel_message_sent = False
        self._register_commands()

    def _read_guild_id(self) -> Optional[int]:
        raw = os.environ.get(self.cfg.alerts.discord_bot_guild_id_env, "").strip()
        if raw.isdigit():
            return int(raw)
        return None

    async def setup_hook(self) -> None:
        # Sync slash commands. With a guild_id this is instant; globally
        # it can take up to an hour for new commands to appear.
        if self.guild_id:
            guild = discord.Object(id=self.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("synced commands to guild %s", self.guild_id)
        else:
            await self.tree.sync()
            log.info("synced commands globally (may take up to ~1h)")

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    def _is_authorized(self, user_id: int) -> bool:
        return not self.allowed_users or user_id in self.allowed_users

    async def _reject_if_not_authorized(self, interaction: discord.Interaction) -> bool:
        if self._is_authorized(interaction.user.id):
            return False
        await interaction.response.send_message(
            "You're not in DISCORD_ALLOWED_USERS. Add your user id and restart the bot.",
            ephemeral=True,
        )
        return True

    # ------------------------------------------------------------------
    # Command tree registration
    # ------------------------------------------------------------------

    def _register_commands(self) -> None:
        bot = self  # closure capture

        @self.tree.command(description="Show account snapshot, open trades, signals today.")
        async def status(interaction: discord.Interaction) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_status_embed, bot.cfg)
            await interaction.followup.send(embed=embed)

        @self.tree.command(name="time", description="Current time in UTC (optional second timezone).")
        @app_commands.describe(
            tz="IANA timezone name, e.g. America/Toronto (optional)",
        )
        async def time_cmd(
            interaction: discord.Interaction,
            tz: Optional[str] = None,
        ) -> None:
            body, err = format_time_slash_reply(
                utc_now=datetime.now(timezone.utc),
                tz_name=tz,
            )
            if err:
                await interaction.response.send_message(err, ephemeral=True)
                return
            await interaction.response.send_message(body, ephemeral=False)

        @self.tree.command(
            name="model",
            description="Swarm LLM bridge backend/model (not the Cursor maintainer agent).",
        )
        async def model_cmd(interaction: discord.Interaction) -> None:
            body = format_model_slash_reply(bot.cfg)
            await interaction.response.send_message(body, ephemeral=False)

        @self.tree.command(description="Show recent signals (most-recent-first).")
        @app_commands.describe(limit="How many signals to show (default 10)")
        async def signals(interaction: discord.Interaction, limit: int = 10) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_signals_embed, bot.cfg, limit)
            await interaction.followup.send(embed=embed)

        @self.tree.command(description="Show accepted WATCH signals (watching list).")
        @app_commands.describe(limit="How many WATCH signals to show (default 10)")
        async def watching(interaction: discord.Interaction, limit: int = 10) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_watching_embed, bot.cfg, limit)
            await interaction.followup.send(embed=embed)

        @self.tree.command(description="Show full stored JSON for one signal id.")
        @app_commands.describe(signal_id="Signal id (from /signals or /watching)")
        async def signal(interaction: discord.Interaction, signal_id: int) -> None:
            await interaction.response.defer(thinking=True)
            embed, file = await asyncio.to_thread(_signal_embed_and_file, bot.cfg, signal_id)
            await interaction.followup.send(embed=embed, file=file)

        @self.tree.command(description="Run one analysis tick on a ticker (calls the LLM if configured).")
        @app_commands.describe(ticker="Symbol, e.g. AAPL or SHOP.TO")
        async def tick(interaction: discord.Interaction, ticker: str) -> None:
            if await bot._reject_if_not_authorized(interaction):
                return
            await interaction.response.defer(thinking=True)
            try:
                embed = await asyncio.to_thread(_tick_embed, bot.cfg, ticker)
            except Exception as e:  # noqa: BLE001
                await interaction.followup.send(f"tick failed: {e}")
                return
            await interaction.followup.send(embed=embed)

        @self.tree.command(name="agents", description="Agent activity stats by role/backend.")
        async def agents_cmd(interaction: discord.Interaction) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_agents_embed, bot.cfg)
            await interaction.followup.send(embed=embed)

        @self.tree.command(description="Token usage and cost by model / day.")
        @app_commands.describe(days="Daily breakdown lookback (default 14)")
        async def cost(interaction: discord.Interaction, days: int = 14) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_cost_embed, bot.cfg, days)
            await interaction.followup.send(embed=embed)

        @self.tree.command(description="Recent reflections (Reflector postmortems).")
        @app_commands.describe(
            ticker="Optional ticker filter",
            limit="How many reflections to show (default 5)",
        )
        async def reflections(
            interaction: discord.Interaction,
            ticker: Optional[str] = None,
            limit: int = 5,
        ) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_reflections_embed, bot.cfg, ticker, limit)
            await interaction.followup.send(embed=embed)

        @self.tree.command(description="Headlines cached in the journal for a ticker.")
        @app_commands.describe(
            ticker="Symbol, e.g. AAPL or SHOP.TO",
            limit="How many articles (max 15, default 8)",
            refresh="If true, pull latest company news from Finnhub into the journal first",
        )
        async def news(
            interaction: discord.Interaction,
            ticker: str,
            limit: int = 8,
            refresh: bool = False,
        ) -> None:
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(_news_embed, bot.cfg, ticker, limit, refresh)
            await interaction.followup.send(embed=embed)

        @self.tree.command(name="paper-buy", description="Submit a market BUY to the paper broker.")
        @app_commands.describe(ticker="Symbol", qty="Number of shares")
        async def paper_buy(
            interaction: discord.Interaction, ticker: str, qty: float
        ) -> None:
            if await bot._reject_if_not_authorized(interaction):
                return
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(
                _paper_trade_embed, bot.cfg, "buy", ticker, qty
            )
            await interaction.followup.send(embed=embed)

        @self.tree.command(name="paper-sell", description="Submit a market SELL to the paper broker.")
        @app_commands.describe(ticker="Symbol", qty="Number of shares")
        async def paper_sell(
            interaction: discord.Interaction, ticker: str, qty: float
        ) -> None:
            if await bot._reject_if_not_authorized(interaction):
                return
            await interaction.response.defer(thinking=True)
            embed = await asyncio.to_thread(
                _paper_trade_embed, bot.cfg, "sell", ticker, qty
            )
            await interaction.followup.send(embed=embed)

        @self.tree.command(
            name="feedback",
            description="Store instructions for the maintainer bundle (see [maintainer] in config).",
        )
        @app_commands.describe(message="What to fix, change, or investigate")
        async def feedback_cmd(interaction: discord.Interaction, message: str) -> None:
            if await bot._reject_if_not_authorized(interaction):
                return
            # Same pattern as other commands: public "thinking" state — ephemeral-only
            # followups are easy to miss in the Discord UI (looks like "no reply").
            await interaction.response.defer(thinking=True)
            try:
                path = await asyncio.to_thread(
                    append_feedback,
                    bot.cfg,
                    user_id=int(interaction.user.id),
                    username=str(interaction.user),
                    message=message,
                )
            except Exception as e:  # noqa: BLE001
                log.exception("feedback: append_feedback failed")
                await interaction.followup.send(f"Could not save feedback: `{e}`")
                return

            rel = _feedback_rel_display(path)
            mention = interaction.user.mention
            allowed = discord.AllowedMentions(users=[interaction.user])
            ack_lines: list[str] = []
            if feedback_includes_hehe_boiii_ack_phrase(message):
                ack_lines.append(f"{mention} HEHE BOIII")
            if feedback_includes_manas_smart_boy_ack_phrase(message):
                ack_lines.append(f"{mention} MANAS IS A SMART BOY")
            if feedback_includes_manas_good_boy_ack_phrase(message):
                ack_lines.append(f"{mention} Manas is a good boy!")
            if feedback_asks_for_model_id_on_discord(message):
                a = bot.cfg.agents
                ack_lines.append(
                    f"{mention} No Cursor maintainer model id here — this is the Discord bot. "
                    f"Swarm bridge: **backend** `{a.backend}`, **model** `{a.model}`. "
                    "Details: **`/model`**."
                )
            body = "\n".join(
                ack_lines
                + [
                    f"{mention} Feedback recorded (`{rel}`).\n"
                    "Included in the next maintainer bundle / daemon maintainer job."
                ]
            )
            await interaction.followup.send(
                body,
                ephemeral=False,
                allowed_mentions=allowed,
            )

        @self.tree.command(name="help", description="Show available commands.")
        async def help_cmd(interaction: discord.Interaction) -> None:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="trading-swarm bot",
                    description=(
                        "/status — account + open + signals today\n"
                        "/signals [limit] — recent signals\n"
                        "/watching [limit] — accepted WATCH signals\n"
                        "/signal SIGNAL_ID — full decision JSON for one signal\n"
                        "/time [tz] — UTC now (optional IANA timezone)\n"
                        "/model — swarm LLM bridge backend + model id\n"
                        "/tick TICKER — run one analysis tick\n"
                        "/agents — agent activity by role/backend\n"
                        "/cost [days] — tokens + cost by model and day\n"
                        "/reflections [ticker] [limit] — recent postmortems\n"
                        "/news TICKER [limit] [refresh] — cached headlines (+ optional Finnhub refresh)\n"
                        "/paper-buy TICKER QTY — paper market BUY\n"
                        "/paper-sell TICKER QTY — paper market SELL\n"
                        "/feedback MESSAGE — log maintainer instructions\n"
                        "(CLI: `swarm notify \"…\"` — bot posts + pings if configured)\n"
                    ),
                    color=0x5865F2,
                ),
                ephemeral=True,
            )

        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            cause: BaseException = error
            if isinstance(error, app_commands.CommandInvokeError):
                cause = error.original
            log.exception("discord slash command failed (command=%s)", interaction.command)
            msg = "Command failed — check the bot host logs."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass

    async def on_ready(self) -> None:  # type: ignore[override]
        log.info(
            "discord bot online: user=%s id=%s guild=%s allowed_users=%s",
            self.user, self.user and self.user.id,
            self.guild_id,
            list(self.allowed_users) or "all",
        )
        if self._on_ready_channel_message_sent:
            return
        payload = on_ready_channel_message_payload(self.cfg)
        if payload is None:
            return
        content, channel_id, mention_uid = payload
        try:
            ch = self.get_channel(channel_id)
            if ch is None:
                ch = await self.fetch_channel(channel_id)
            if mention_uid is not None:
                allowed = discord.AllowedMentions(users=[discord.Object(id=mention_uid)])
            else:
                allowed = discord.AllowedMentions.none()
            await ch.send(content, allowed_mentions=allowed)
            log.info("discord: sent on-ready channel message (channel_id=%s)", channel_id)
        except Exception as e:  # noqa: BLE001
            log.warning("discord: on_ready channel message failed: %s", e)
            return
        self._on_ready_channel_message_sent = True


# ---------------------------------------------------------------------------
# Slash-command implementations.
#
# These functions run in a worker thread, so they may do synchronous IO
# (open a Journal, hit yfinance, call the LLM bridge). They each open and
# close their own Journal — no shared state.
# ---------------------------------------------------------------------------


def _open_journal(cfg) -> Journal:
    return Journal(cfg.app.data_dir / "swarm.db")


def _status_embed(cfg) -> "discord.Embed":
    broker = build_broker(cfg)
    snap = broker.account_snapshot()
    positions = broker.list_positions()
    with _open_journal(cfg) as j:
        s = stats_summary(j)
        md = max_drawdown(j) or {}
        open_trade_rows = j.open_trades()

    fields: list[dict] = [
        {
            "name": "Cash / Equity",
            "value": f"{snap.cash:,.2f} / {snap.equity:,.2f} {snap.currency}",
            "inline": False,
        },
        {
            "name": "Open positions",
            "value": str(len(positions)),
            "inline": True,
        },
        {
            "name": "Open trades",
            "value": str(len(open_trade_rows)),
            "inline": True,
        },
        {
            "name": "Signals today",
            "value": str(s.get("signals_today") or 0),
            "inline": True,
        },
        {
            "name": "Max drawdown %",
            "value": f"{(md.get('min_drawdown_pct') or 0):+.2%}",
            "inline": True,
        },
    ]
    if positions:
        rows = "\n".join(
            f"• {p.symbol.ticker} {p.qty:g} @ {p.avg_price:,.4f}"
            for p in positions[:10]
        )
        fields.append({"name": "Positions", "value": rows, "inline": False})

    embed = discord.Embed(
        title="trading-swarm status",
        color=0x5865F2,
        timestamp=datetime.now(timezone.utc),
    )
    for f in fields:
        embed.add_field(name=f["name"], value=f["value"], inline=f.get("inline", False))
    return embed


def _signals_embed(cfg, limit: int) -> "discord.Embed":
    limit = max(1, min(int(limit), 25))
    with _open_journal(cfg) as j:
        rows = j.query(
            "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis "
            "FROM signals ORDER BY ts DESC LIMIT ?",
            (limit,),
        )

    embed = discord.Embed(title=f"recent signals (last {limit})", color=0x5865F2)
    if not rows:
        embed.description = "No signals yet."
        return embed
    body_lines: list[str] = []
    for r in rows:
        marker = "✅" if r.get("accepted") else "•"
        body_lines.append(
            f"{marker} `#{r.get('id')}` {r.get('ts','')[:19]} "
            f"**{str(r.get('side','?')).upper()}** {r.get('ticker','?')} "
            f"conf={float(r.get('confidence') or 0):.2f} "
            f"hz={r.get('horizon','?')}\n"
            f"  {_truncate(str(r.get('thesis') or ''), 180)}"
        )
    embed.description = _truncate("\n".join(body_lines), 3800)
    return embed


def _watching_embed(cfg, limit: int) -> "discord.Embed":
    limit = max(1, min(int(limit), 25))
    with _open_journal(cfg) as j:
        rows = j.query(
            "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis "
            "FROM signals "
            "WHERE accepted = 1 AND lower(side) = 'watch' "
            "ORDER BY ts DESC LIMIT ?",
            (limit,),
        )

    embed = discord.Embed(title=f"watching (accepted WATCH) (last {limit})", color=0x5865F2)
    if not rows:
        embed.description = "No accepted WATCH signals yet."
        return embed
    body_lines: list[str] = []
    for r in rows:
        body_lines.append(
            f"✅ `#{r.get('id')}` {r.get('ts','')[:19]} "
            f"**WATCH** {r.get('ticker','?')} "
            f"conf={float(r.get('confidence') or 0):.2f} "
            f"hz={r.get('horizon','?')}\n"
            f"  {_truncate(str(r.get('thesis') or ''), 180)}"
        )
    embed.description = _truncate("\n".join(body_lines), 3800)
    return embed


def _signal_embed_and_file(cfg, signal_id: int) -> tuple["discord.Embed", "discord.File"]:
    with _open_journal(cfg) as j:
        rows = j.query(
            "SELECT id, ts, ticker, side, confidence, horizon, accepted, thesis, payload_json "
            "FROM signals WHERE id = ?",
            (int(signal_id),),
        )

    if not rows:
        embed = discord.Embed(
            title="signal not found",
            description=f"No signal with id={signal_id}",
            color=0xE74C3C,
        )
        data = {"error": "not_found", "signal_id": signal_id}
    else:
        r = rows[0]
        embed = discord.Embed(
            title=f"signal #{r.get('id')} {r.get('ticker')}",
            description=(
                f"{str(r.get('side','?')).upper()} | "
                f"accepted={int(r.get('accepted') or 0)} | "
                f"conf={float(r.get('confidence') or 0):.2f} | "
                f"hz={r.get('horizon','?')}\n"
                f"ts={str(r.get('ts') or '')[:19]}"
            ),
            color=0x2ECC71 if int(r.get("accepted") or 0) else 0xE67E22,
        )
        embed.add_field(
            name="Thesis",
            value=_truncate(str(r.get("thesis") or "-"), 1000),
            inline=False,
        )
        try:
            data = json.loads(r.get("payload_json") or "{}") or {}
        except Exception:
            data = {"payload_json": r.get("payload_json")}

    raw = json.dumps(data, indent=2, default=str)
    bio = io.BytesIO(raw.encode("utf-8"))
    file = discord.File(fp=bio, filename=f"signal_{signal_id}.json")
    return embed, file


def _tick_embed(cfg, ticker: str) -> "discord.Embed":
    sym = _resolve_symbol(ticker, cfg.watchlist)
    bridge = build_bridge(cfg)
    md = build_market_data(cfg)
    broker = build_broker(cfg)
    embedder = build_embedder(cfg.agents.embedding_model, cfg.agents.embedding_dim)
    journal = _open_journal(cfg)
    try:
        result = analyze(
            sym, cfg=cfg, journal=journal, bridge=bridge,
            broker=broker, market=md, embedder=embedder,
        )
    finally:
        journal.close()

    if result.get("skipped"):
        return discord.Embed(
            title=f"tick {sym.ticker}: skipped",
            description=str(result["skipped"]),
            color=0xE67E22,
        )

    analyst = result.get("analyst") or {}
    risk = result.get("risk") or {}
    accepted = bool(risk.get("accepted"))
    color = 0x2ECC71 if accepted else 0xE67E22
    embed = discord.Embed(
        title=f"tick {sym.ticker}: {'ACCEPTED' if accepted else 'BLOCKED'}",
        description=(
            f"signal_id={result.get('signal_id')} "
            f"trade_id={result.get('trade_id')}"
        ),
        color=color,
    )
    embed.add_field(
        name="Action",
        value=(
            f"{str(analyst.get('side','?')).upper()} | "
            f"conf {float(analyst.get('confidence') or 0):.2f} | "
            f"hz {analyst.get('horizon','?')}"
        ),
        inline=False,
    )
    embed.add_field(
        name="Thesis",
        value=_truncate(str(analyst.get("thesis") or "-"), 900),
        inline=False,
    )
    return embed


def _agents_embed(cfg) -> "discord.Embed":
    with _open_journal(cfg) as j:
        rows = agent_activity(j)
    embed = discord.Embed(title="agent activity", color=0x5865F2)
    if not rows:
        embed.description = "No agent_runs recorded yet."
        return embed
    lines = ["`role`/`backend`  calls/ok/err  avg_ms  cost"]
    for r in rows:
        lines.append(
            f"`{r.get('role')}/{r.get('backend')}`  "
            f"{r.get('calls')}/{r.get('ok')}/{r.get('errors')}  "
            f"{float(r.get('avg_latency_ms') or 0):.0f}ms  "
            f"${float(r.get('total_cost_usd') or 0):.4f}"
        )
    embed.description = _truncate("\n".join(lines), 3800)
    return embed


def _cost_embed(cfg, days: int) -> "discord.Embed":
    days = max(1, min(int(days), 60))
    with _open_journal(cfg) as j:
        by_model = j.query(
            "SELECT model, backend, calls, ok, tokens_in, tokens_out, cost_usd "
            "FROM v_cost_by_model ORDER BY cost_usd DESC, calls DESC LIMIT 10"
        )
        daily = j.query(
            "SELECT day, calls, tokens_in, tokens_out, cost_usd FROM v_cost_daily "
            "WHERE day >= date('now', ?) ORDER BY day DESC",
            (f"-{int(days)} days",),
        )
        totals = j.query(
            "SELECT COUNT(*) AS calls, "
            " SUM(COALESCE(tokens_in,0)) AS tokens_in, "
            " SUM(COALESCE(tokens_out,0)) AS tokens_out, "
            " ROUND(SUM(COALESCE(cost_usd,0)),6) AS cost_usd "
            "FROM agent_runs"
        )

    embed = discord.Embed(
        title=f"cost & token usage (estimated, last {days}d)",
        color=0x5865F2,
    )
    if totals:
        t = totals[0]
        embed.add_field(
            name="Lifetime totals",
            value=(
                f"calls={t.get('calls')}\n"
                f"tokens_in={int(t.get('tokens_in') or 0):,}\n"
                f"tokens_out={int(t.get('tokens_out') or 0):,}\n"
                f"cost=${float(t.get('cost_usd') or 0):.6f}"
            ),
            inline=False,
        )
    if by_model:
        lines = []
        for r in by_model:
            lines.append(
                f"`{r.get('model','?')}/{r.get('backend','?')}` "
                f"calls={r.get('calls')} "
                f"in={int(r.get('tokens_in') or 0):,} "
                f"out={int(r.get('tokens_out') or 0):,} "
                f"${float(r.get('cost_usd') or 0):.4f}"
            )
        embed.add_field(
            name="By model",
            value=_truncate("\n".join(lines), 1024),
            inline=False,
        )
    if daily:
        lines = []
        for r in daily:
            lines.append(
                f"`{r.get('day')}` "
                f"calls={r.get('calls')} "
                f"in={int(r.get('tokens_in') or 0):,} "
                f"out={int(r.get('tokens_out') or 0):,} "
                f"${float(r.get('cost_usd') or 0):.4f}"
            )
        embed.add_field(
            name="By day",
            value=_truncate("\n".join(lines), 1024),
            inline=False,
        )
    return embed


def _reflections_embed(cfg, ticker: Optional[str], limit: int) -> "discord.Embed":
    limit = max(1, min(int(limit), 10))
    with _open_journal(cfg) as j:
        rows = j.recent_reflections(ticker=ticker, limit=limit)

    title = "recent reflections" + (f" — {ticker.upper()}" if ticker else "")
    embed = discord.Embed(title=title, color=0x9B59B6)
    if not rows:
        embed.description = "No reflections yet."
        return embed
    for r in rows:
        try:
            tags = json.loads(r.get("tags_json") or "[]")
        except json.JSONDecodeError:
            tags = []
        embed.add_field(
            name=f"#{r.get('id')} {r.get('ticker','?')} pnl={float(r.get('pnl') or 0):+.2f}",
            value=_truncate(
                str(r.get("note_text") or "")
                + ("\n\n_tags:_ " + ", ".join(tags) if tags else ""),
                1024,
            ),
            inline=False,
        )
    return embed


def _news_embed(
    cfg, ticker: str, limit: int, refresh: bool
) -> "discord.Embed":
    """Show ``recent_news_for`` rows. Optionally call Finnhub first (same adapter
    as the daemon)."""

    limit = max(1, min(int(limit), 15))
    sym = _resolve_symbol(ticker, cfg.watchlist)
    ticker_u = sym.ticker.upper()

    refreshed_note = ""
    journal = _open_journal(cfg)
    try:
        if refresh:
            np = build_news(cfg)
            if np is None:
                refreshed_note = "refresh skipped: providers.news is `none`."
            else:
                try:
                    since = datetime.now(timezone.utc) - timedelta(days=3)
                    items = np.feed([sym], since=since, limit=50)
                    n = journal.upsert_news(items)
                    refreshed_note = f"Pulled **{len(items)}** from {np.name}; **{n}** rows upserted."
                except Exception as e:  # noqa: BLE001
                    refreshed_note = f"refresh failed: {e}"
        rows = journal.recent_news_for(ticker_u, limit=limit)
    finally:
        journal.close()

    embed = discord.Embed(
        title=f"News — {ticker_u}",
        color=0x2ECC71,
        timestamp=datetime.now(timezone.utc),
    )

    if not rows:
        desc = refreshed_note + "\n\n" if refreshed_note else ""
        desc += (
            "No headlines in SQLite for this ticker.\n\n"
            "Add **`" + ticker_u + "`** to **`watchlist`** in `config.toml`, set "
            "**`providers.news = \"finnhub\"`** + **`FINNHUB_API_KEY`**, then:\n"
            "• **`/news " + ticker_u + "`** with **`refresh: True`**, or\n"
            "• run **`python -m swarm daemon`** (news job on a timer)."
        )
        embed.description = _truncate(desc, 3900)
        return embed

    lines: list[str] = []
    if refreshed_note:
        lines.append(refreshed_note)
        lines.append("")
    for n_item in rows:
        ts = n_item.ts.isoformat()[:19]
        src = _truncate(n_item.source, 24)
        title = _truncate(n_item.title, 160)
        lines.append(f"**[{ts}]** `{src}`\n{title}\n<{n_item.url}>")
    body = "\n\n".join(lines)
    embed.description = _truncate(body, 3900)
    embed.set_footer(text="SQLite journal · toggle refresh:true to pull Finnhub")
    return embed


def _paper_trade_embed(cfg, side_str: str, ticker: str, qty: float) -> "discord.Embed":
    sym = _resolve_symbol(ticker, cfg.watchlist)
    side = Side(side_str)
    broker = build_broker(cfg)
    est: Optional[float] = None
    try:
        md = build_market_data(cfg)
        est = float(md.get_quote(sym).last or 0) * float(qty)
    except Exception:  # noqa: BLE001
        est = None
    op = "open_buy" if side_str == "buy" else "open_sell"
    br = execution_block_reason(cfg, broker, op=op, est_notional_usd=est, trade_row=None)
    if br:
        return discord.Embed(
            title=f"order blocked: {side.value.upper()} {qty:g} {sym.ticker}",
            description=br,
            color=0xE67E22,
        )
    order = Order(
        symbol=sym, side=side, qty=qty, type=OrderType.MARKET,
        client_id=str(uuid.uuid4()),
    )
    try:
        result = broker.submit_order(order)
    except Exception as e:  # noqa: BLE001
        return discord.Embed(
            title=f"order rejected: {side.value.upper()} {qty:g} {sym.ticker}",
            description=str(e),
            color=0xE74C3C,
        )

    with _open_journal(cfg) as j:
        j.record_order(result)
        for f in broker.list_recent_fills():
            if f.order_client_id == result.client_id:
                j.record_fill(f)
        j.record_snapshot(broker.account_snapshot())

    return discord.Embed(
        title=f"{side.value.upper()} filled: {result.qty:g} {sym.ticker}",
        description=f"avg {float(result.avg_fill_price or 0):,.4f}",
        color=0x2ECC71,
    )


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def run(cfg=None) -> None:
    """Start the bot. Blocks until Ctrl+C."""
    cfg = cfg or cfg_module.load()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s — %(message)s",
    )

    token = os.environ.get(cfg.alerts.discord_bot_token_env, "").strip()
    if not token:
        raise RuntimeError(
            f"{cfg.alerts.discord_bot_token_env} is not set. Create a Discord "
            "application + bot at https://discord.com/developers/applications, "
            "copy the token, and put it in .env."
        )

    bot = SwarmBot(cfg)
    bot.run(token, log_handler=None)  # use root logger we configured above


if __name__ == "__main__":  # pragma: no cover
    run()
