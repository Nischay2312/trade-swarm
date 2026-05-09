"""TOML config loader.

Looks for ``config.toml`` in the repo root by default (override with
``SWARM_CONFIG`` env var or by passing ``path=`` explicitly). Falls back to
``config.example.toml`` so the project is runnable on a fresh checkout
before the user has copied the example.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - py3.10 path
    import tomli as tomllib  # type: ignore[no-redef]

from swarm.core import AssetClass, Symbol


REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")


@dataclass
class AppConfig:
    data_dir: Path = REPO_ROOT / "data"
    base_currency: str = "USD"


@dataclass
class ProviderConfig:
    market_data: str = "yfinance"
    news: str = "none"
    broker: str = "paper"
    finnhub_api_key_env: str = "FINNHUB_API_KEY"
    alpaca_api_key_env: str = "ALPACA_API_KEY"
    alpaca_api_secret_env: str = "ALPACA_API_SECRET"
    alpaca_base_url_env: str = "ALPACA_BASE_URL"


@dataclass
class RiskConfig:
    max_position_pct: float = 0.05
    max_sector_pct: float = 0.25
    min_confidence: float = 0.6
    earnings_blackout_days: int = 2


@dataclass
class CuratorConfig:
    """Keyword guard-rails layered on headlines before Risk sees the dossier."""

    enabled: bool = False
    block_keywords: list[str] = field(default_factory=list)


@dataclass
class PaperConfig:
    starting_cash: float = 100_000.0
    currency: str = "USD"


@dataclass
class AgentsConfig:
    """Configures the LLM bridge.

    ``backend = "auto"`` (default) tries SDK -> CLI -> stub in that order
    so the daemon Just Works regardless of which Cursor surfaces the
    user has installed. Force a backend explicitly when debugging or
    benchmarking.
    """

    backend: str = "auto"  # auto | stub | sdk | cli
    # For Cursor local runtime, a concrete model id is required. "composer-2"
    # is broadly available; override in config.toml if you prefer another.
    model: str = "composer-2"
    timeout_sec: int = 90
    retries: int = 1
    embedding_model: str = "hash-stub"
    embedding_dim: int = 256
    sdk_bridge_dir: str = "agents-bridge"  # relative to repo root
    cli_binary: str = "cursor-agent"
    auto_open_paper: bool = True  # auto-submit paper orders when Risk accepts (no human click)


@dataclass
class DaemonConfig:
    tick_minutes: int = 30        # how often to run the analyst pipeline per ticker
    news_minutes: int = 15        # how often to refresh news
    snapshot_minutes: int = 5     # mark-to-market interval
    max_concurrent_ticks: int = 1 # serialise ticks; APScheduler thread pool size


@dataclass
class DiscoveryConfig:
    """Harvest tickers beyond ``config.toml`` watchlist — merged at tick time."""

    enabled: bool = True
    ttl_hours: int = 72           # prune + list window for discovery_candidates
    merge_limit: int = 35         # max extra symbols merged per daemon pass
    finnhub_general: bool = True  # scrape ``related`` on Finnhub /news ``general``
    reddit_enabled: bool = True
    reddit_subreddits: list[str] = field(
        default_factory=lambda: ["wallstreetbets", "stocks", "investing"]
    )
    reddit_posts: int = 28
    rss_feeds: list[str] = field(default_factory=list)
    rss_feed_limit: int = 8
    discovery_interval_minutes: int = 45


@dataclass
class PortfolioConfig:
    """Portfolio-level rotation/sizing layer."""

    enabled: bool = True
    max_positions: int = 6
    max_actions_per_tick: int = 3
    close_reason: str = "rotate"
    # Sizing / risk overlays:
    max_position_pct: float = 0.08          # cap per-name notional as % of equity
    target_vol_20d_pct: float = 2.0         # daily vol target (percent, not annualized)
    corr_max: float = 0.85                  # reject opens if too correlated with existing book
    pause_on_drawdown_pct: float = -12.0    # pause new opens when drawdown <= this
    drawdown_lookback_days: int = 30
    # Optional: map tickers to sectors so sector caps can apply (manual, best-effort).
    sector_map: dict[str, str] = field(default_factory=dict)
    max_sector_pct: float = 0.35            # cap sector notional as % of equity


@dataclass
class AlertsConfig:
    enabled: bool = True
    provider: str = "discord"  # discord | none
    accepted_only: bool = True
    # Outbound webhook (one-way fire-and-forget alerts).
    discord_webhook_env: str = "DISCORD_WEBHOOK_URL"
    discord_username: str = "trading-swarm"
    discord_mention_user_id_env: str = "DISCORD_MENTION_USER_ID"
    # Optional inbound bot (slash commands). Reads token + optional guild
    # from env vars. The bot is a separate process (`swarm discord`); these
    # settings only affect *its* startup.
    discord_bot_token_env: str = "DISCORD_BOT_TOKEN"
    discord_bot_guild_id_env: str = "DISCORD_GUILD_ID"
    # Optional list of Discord user ids allowed to invoke commands. Empty =
    # anyone in the channel can. The env var is comma-separated. Trading
    # commands (paper-buy, paper-sell, tick) always go through the same
    # journal, so an unrestricted bot in a private server is usually fine.
    discord_bot_allowed_users_env: str = "DISCORD_ALLOWED_USERS"
    # Numeric channel id where `swarm notify` posts (bot needs Send Messages).
    discord_notify_channel_env: str = "DISCORD_NOTIFY_CHANNEL_ID"
    # If set in the environment, the slash bot sends this text once when it first
    # connects (same channel as ``discord_notify_channel_env``). Use for a harmless
    # boot ping (e.g. after deploy). Empty = disabled.
    discord_on_ready_message_env: str = "DISCORD_ON_READY_MESSAGE"


@dataclass
class ExecutionConfig:
    """Pre-trade checks for Alpaca (cash account, PDT-safe margin, session hours).

    ``standard`` — no extra client-side gates (broker still enforces rules).
    ``cash`` — require Alpaca clock open; optional same-day close block; cap BUY
        notional by ``buying_power`` from /v2/account.
    ``pdt_safe`` — everything in ``cash``, plus block closes when the position
        was opened the same NYSE calendar day (avoids day-trade-shaped exits);
        and block **opens** when ``daytrade_count`` is already at/below headroom.
    """

    mode: str = "standard"  # standard | cash | pdt_safe
    block_same_day_close: bool = True
    # If ``daytrade_count`` >= this on ``pdt_safe`` mode, skip new opens. Use
    # ``3`` on small margin accounts; ``999`` disables (default).
    pdt_skip_opens_at_daytrade_count: int = 999
    strict_preflight: bool = True  # on clock/account fetch error, block the order


@dataclass
class MaintainerConfig:
    """Automated maintainer: bundle logs + Discord feedback, scan health, optionally
    invoke ``cursor-agent`` and/or a shell repair hook, then notify on Discord.

    * ``invoke_cursor_cli`` runs the Cursor ``agent`` CLI headlessly (see maintainer module).
    * ``repair_command`` runs after the agent when set (e.g. restart script).

    Placeholders for ``repair_command``: ``{bundle_path}``, ``{data_dir}``, ``{repo_root}``,
    ``{health_json}`` (compact JSON list of finding ids).
    """

    enabled: bool = False
    interval_minutes: int = 20
    log_glob: str = "logs/*.log"
    log_tail_lines: int = 400
    feedback_tail_entries: int = 40
    health_scan_enabled: bool = True
    # Run Cursor ``agent`` CLI headlessly (``--print --trust``; prompt via argv).
    # Requires ``CURSOR_API_KEY`` and ``agent_cli_binary`` / ``agents.cli_binary``.
    invoke_cursor_cli: bool = False
    agent_cli_binary: str = ""  # empty → use [agents].cli_binary
    agent_timeout_sec: int = 900
    repair_command: str = ""
    repair_use_shell: bool = True
    repair_timeout_sec: int = 3600
    # Use discord_bot_notify (DISCORD_NOTIFY_CHANNEL_ID + bot token).
    notify_discord: bool = True
    # always | issues_or_feedback | errors_only | never
    notify_when: str = "issues_or_feedback"
    notify_mention: bool = True
    notify_cooldown_minutes: int = 45


@dataclass
class Config:
    app: AppConfig = field(default_factory=AppConfig)
    providers: ProviderConfig = field(default_factory=ProviderConfig)
    curator: CuratorConfig = field(default_factory=CuratorConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)
    agents: AgentsConfig = field(default_factory=AgentsConfig)
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    portfolio: PortfolioConfig = field(default_factory=PortfolioConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    maintainer: MaintainerConfig = field(default_factory=MaintainerConfig)
    watchlist: list[Symbol] = field(default_factory=list)
    source_path: Path | None = None


def _env_truthy(name: str) -> Optional[bool]:
    """Parse ``1``/``true``/``yes``/``on`` or ``0``/``false``/``no``/``off`` from env."""
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def _resolve_path(p: Path | None) -> Path:
    if p is not None:
        return p
    env = os.environ.get("SWARM_CONFIG")
    if env:
        return Path(env)
    user = REPO_ROOT / "config.toml"
    if user.exists():
        return user
    return REPO_ROOT / "config.example.toml"


def _coerce_watchlist(raw: list[dict[str, Any]]) -> list[Symbol]:
    out: list[Symbol] = []
    for entry in raw:
        try:
            asset_class = AssetClass(entry.get("asset_class", "equity"))
        except ValueError:
            asset_class = AssetClass.EQUITY
        out.append(
            Symbol(
                ticker=str(entry["ticker"]).strip(),
                exchange=str(entry.get("exchange", "")).strip(),
                asset_class=asset_class,
                currency=str(entry.get("currency", "USD")).strip().upper(),
            )
        )
    return out


def load(path: Path | None = None) -> Config:
    resolved = _resolve_path(path)
    with resolved.open("rb") as f:
        raw = tomllib.load(f)

    app_raw = raw.get("app", {}) or {}
    data_dir = Path(app_raw.get("data_dir", "./data"))
    if not data_dir.is_absolute():
        data_dir = (REPO_ROOT / data_dir).resolve()

    providers_raw = raw.get("providers", {}) or {}
    risk_raw = raw.get("risk", {}) or {}
    paper_raw = raw.get("paper", {}) or {}
    agents_raw = raw.get("agents", {}) or {}
    daemon_raw = raw.get("daemon", {}) or {}
    alerts_raw = raw.get("alerts", {}) or {}
    curator_raw = raw.get("curator", {}) or {}
    discovery_raw = raw.get("discovery", {}) or {}
    portfolio_raw = raw.get("portfolio", {}) or {}
    execution_raw = raw.get("execution", {}) or {}
    maintainer_raw = raw.get("maintainer", {}) or {}
    rss_list = discovery_raw.get("rss_feeds") or []
    if not isinstance(rss_list, list):
        rss_list = []

    reddit_subs = discovery_raw.get("reddit_subreddits") or [
        "wallstreetbets",
        "stocks",
        "investing",
    ]
    if not isinstance(reddit_subs, list):
        reddit_subs = ["wallstreetbets", "stocks"]

    block_kw = curator_raw.get("block_keywords") or []
    if not isinstance(block_kw, list):
        block_kw = []

    cfg = Config(
        app=AppConfig(
            data_dir=data_dir,
            base_currency=str(app_raw.get("base_currency", "USD")).upper(),
        ),
        providers=ProviderConfig(
            market_data=str(providers_raw.get("market_data", "yfinance")),
            news=str(providers_raw.get("news", "none")),
            broker=str(providers_raw.get("broker", "paper")),
            finnhub_api_key_env=str(
                providers_raw.get("finnhub_api_key_env", "FINNHUB_API_KEY")
            ),
            alpaca_api_key_env=str(
                providers_raw.get("alpaca_api_key_env", "ALPACA_API_KEY")
            ),
            alpaca_api_secret_env=str(
                providers_raw.get("alpaca_api_secret_env", "ALPACA_API_SECRET")
            ),
            alpaca_base_url_env=str(
                providers_raw.get("alpaca_base_url_env", "ALPACA_BASE_URL")
            ),
        ),
        curator=CuratorConfig(
            enabled=bool(curator_raw.get("enabled", False)),
            block_keywords=[str(x).strip() for x in block_kw if str(x).strip()],
        ),
        risk=RiskConfig(
            max_position_pct=float(risk_raw.get("max_position_pct", 0.05)),
            max_sector_pct=float(risk_raw.get("max_sector_pct", 0.25)),
            min_confidence=float(risk_raw.get("min_confidence", 0.6)),
            earnings_blackout_days=int(risk_raw.get("earnings_blackout_days", 2)),
        ),
        paper=PaperConfig(
            starting_cash=float(paper_raw.get("starting_cash", 100_000.0)),
            currency=str(paper_raw.get("currency", "USD")).upper(),
        ),
        agents=AgentsConfig(
            backend=str(agents_raw.get("backend", "auto")).lower(),
            model=str(agents_raw.get("model", "auto")),
            timeout_sec=int(agents_raw.get("timeout_sec", 90)),
            retries=int(agents_raw.get("retries", 1)),
            embedding_model=str(agents_raw.get("embedding_model", "hash-stub")),
            embedding_dim=int(agents_raw.get("embedding_dim", 256)),
            sdk_bridge_dir=str(agents_raw.get("sdk_bridge_dir", "agents-bridge")),
            cli_binary=str(agents_raw.get("cli_binary", "cursor-agent")),
            auto_open_paper=bool(agents_raw.get("auto_open_paper", True)),
        ),
        daemon=DaemonConfig(
            tick_minutes=int(daemon_raw.get("tick_minutes", 30)),
            news_minutes=int(daemon_raw.get("news_minutes", 15)),
            snapshot_minutes=int(daemon_raw.get("snapshot_minutes", 5)),
            max_concurrent_ticks=int(daemon_raw.get("max_concurrent_ticks", 1)),
        ),
        discovery=DiscoveryConfig(
            enabled=bool(discovery_raw.get("enabled", True)),
            ttl_hours=int(discovery_raw.get("ttl_hours", 72)),
            merge_limit=int(discovery_raw.get("merge_limit", 35)),
            finnhub_general=bool(discovery_raw.get("finnhub_general", True)),
            reddit_enabled=bool(discovery_raw.get("reddit_enabled", True)),
            reddit_subreddits=[
                str(s).strip() for s in reddit_subs if str(s).strip()
            ],
            reddit_posts=int(discovery_raw.get("reddit_posts", 28)),
            rss_feeds=[str(u).strip() for u in rss_list if str(u).strip()],
            rss_feed_limit=int(discovery_raw.get("rss_feed_limit", 8)),
            discovery_interval_minutes=int(
                discovery_raw.get("discovery_interval_minutes", 45)
            ),
        ),
        portfolio=PortfolioConfig(
            enabled=bool(portfolio_raw.get("enabled", True)),
            max_positions=int(portfolio_raw.get("max_positions", 6)),
            max_actions_per_tick=int(portfolio_raw.get("max_actions_per_tick", 3)),
            close_reason=str(portfolio_raw.get("close_reason", "rotate")),
            max_position_pct=float(portfolio_raw.get("max_position_pct", 0.08)),
            target_vol_20d_pct=float(portfolio_raw.get("target_vol_20d_pct", 2.0)),
            corr_max=float(portfolio_raw.get("corr_max", 0.85)),
            pause_on_drawdown_pct=float(portfolio_raw.get("pause_on_drawdown_pct", -12.0)),
            drawdown_lookback_days=int(portfolio_raw.get("drawdown_lookback_days", 30)),
            sector_map={
                str(k).strip().upper(): str(v).strip()
                for k, v in (portfolio_raw.get("sector_map", {}) or {}).items()
                if str(k).strip() and str(v).strip()
            }
            if isinstance(portfolio_raw.get("sector_map", {}) or {}, dict)
            else {},
            max_sector_pct=float(portfolio_raw.get("max_sector_pct", 0.35)),
        ),
        execution=ExecutionConfig(
            mode=str(execution_raw.get("mode", "standard")).lower(),
            block_same_day_close=bool(
                execution_raw.get("block_same_day_close", True)
            ),
            pdt_skip_opens_at_daytrade_count=int(
                execution_raw.get("pdt_skip_opens_at_daytrade_count", 999)
            ),
            strict_preflight=bool(execution_raw.get("strict_preflight", True)),
        ),
        maintainer=MaintainerConfig(
            enabled=bool(maintainer_raw.get("enabled", False)),
            interval_minutes=int(maintainer_raw.get("interval_minutes", 20)),
            log_glob=str(maintainer_raw.get("log_glob", "logs/*.log")),
            log_tail_lines=int(maintainer_raw.get("log_tail_lines", 400)),
            feedback_tail_entries=int(
                maintainer_raw.get("feedback_tail_entries", 40)
            ),
            health_scan_enabled=bool(
                maintainer_raw.get("health_scan_enabled", True)
            ),
            invoke_cursor_cli=bool(
                maintainer_raw.get("invoke_cursor_cli", False)
            ),
            agent_cli_binary=str(maintainer_raw.get("agent_cli_binary", "")),
            agent_timeout_sec=int(maintainer_raw.get("agent_timeout_sec", 900)),
            repair_command=str(maintainer_raw.get("repair_command", "")),
            repair_use_shell=bool(maintainer_raw.get("repair_use_shell", True)),
            repair_timeout_sec=int(maintainer_raw.get("repair_timeout_sec", 3600)),
            notify_discord=bool(maintainer_raw.get("notify_discord", True)),
            notify_when=str(
                maintainer_raw.get("notify_when", "issues_or_feedback")
            ).lower(),
            notify_mention=bool(maintainer_raw.get("notify_mention", True)),
            notify_cooldown_minutes=int(
                maintainer_raw.get("notify_cooldown_minutes", 45)
            ),
        ),
        alerts=AlertsConfig(
            enabled=bool(alerts_raw.get("enabled", True)),
            provider=str(alerts_raw.get("provider", "discord")).lower(),
            accepted_only=bool(alerts_raw.get("accepted_only", True)),
            discord_webhook_env=str(
                alerts_raw.get("discord_webhook_env", "DISCORD_WEBHOOK_URL")
            ),
            discord_username=str(
                alerts_raw.get("discord_username", "trading-swarm")
            ),
            discord_mention_user_id_env=str(
                alerts_raw.get(
                    "discord_mention_user_id_env",
                    "DISCORD_MENTION_USER_ID",
                )
            ),
            discord_bot_token_env=str(
                alerts_raw.get("discord_bot_token_env", "DISCORD_BOT_TOKEN")
            ),
            discord_bot_guild_id_env=str(
                alerts_raw.get("discord_bot_guild_id_env", "DISCORD_GUILD_ID")
            ),
            discord_bot_allowed_users_env=str(
                alerts_raw.get(
                    "discord_bot_allowed_users_env", "DISCORD_ALLOWED_USERS"
                )
            ),
            discord_notify_channel_env=str(
                alerts_raw.get(
                    "discord_notify_channel_env", "DISCORD_NOTIFY_CHANNEL_ID"
                )
            ),
            discord_on_ready_message_env=str(
                alerts_raw.get(
                    "discord_on_ready_message_env", "DISCORD_ON_READY_MESSAGE"
                )
            ),
        ),
        watchlist=_coerce_watchlist(raw.get("watchlist", []) or []),
        source_path=resolved,
    )

    cfg.app.data_dir.mkdir(parents=True, exist_ok=True)

    ao = _env_truthy("SWARM_AUTO_OPEN_PAPER")
    if ao is not None:
        cfg.agents.auto_open_paper = ao

    return cfg
