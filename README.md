# trading-swarm

Personal, self-hosted trading research bot. Scouts markets and news, runs short-lived
LLM agents to analyze candidates, journals every decision, and paper-trades the
flows you configure. **`agents.auto_open_paper`** defaults to **true** — when Risk accepts
a signal, the daemon can **open paper positions without asking you** (turn it off if you want
Discord/CLI only). **`swarm serve`** keeps the scheduler **and** the Discord slash bot up together.

> Status: **Milestone 6 (in progress) — Alpaca paper broker, merged Finnhub news,
> stop / take-profit exits, keyword curator hooks, HTML dashboard**. Building on M3’s
> real news, Discord stack, horizon auto-close + Reflector, token/cost journaling.
> **`swarm notify`** posts one-off pings via your Discord bot (`DISCORD_NOTIFY_CHANNEL_ID`).

## What's working today

- Pluggable adapters for **market data** (yfinance), **news**
  (`finnhub`, **`finnhub_agg`** merges company-news + Finnhub general headlines),
  optional **`[discovery]`** merges hot tickers (Finnhub general related, Reddit, RSS)
  into the effective watchlist,
  **`[portfolio]`** adds a portfolio-manager rotation layer (auto-paper open/close),
  **broker** (**local paper** with journal replay **or Alpaca REST** —
  ``broker = "alpaca_paper"`` with ``ALPACA_*`` keys + ``ALPACA_BASE_URL`` for paper —
  swap via TOML), asset-class agnostic for future adapters.
- **SQLite journal** as single source of truth: bars, news, signals, orders, fills,
  trades, account snapshots, **agent runs (audit trail)**, **reflections**, and
  **embeddings**.
- **APScheduler daemon**: refresh prices/news, MTM tick, analyzer pipeline,
  **horizon-expired closes**, **`stop-take`** (when analyst ``stop_price`` /
  ``target_price`` populated on ``trades``), **curator scan** logs for
  **`[curator].block_keywords`**, Reflector runs on exits.
- **Agent pipeline** (Scout → Analyst → Critic → Risk → optional paper open) with
  Pydantic-validated JSON contracts at every boundary, retried on schema failure,
  every call logged to `agent_runs`.
- **Bridge layer** — one Python interface, three swappable backends:
  - **Stub** (default, offline, deterministic) — proves the loop without API keys.
  - **`@cursor/sdk` via Node subprocess** — the recommended real backend. Now uses
    `Agent.create + send + wait` so we capture both `agentId` and `runId`.
  - **`cursor-agent` CLI** — alternative if you'd rather not run Node.
- **Token + cost tracking** — every agent call records `tokens_in`, `tokens_out`,
  `model`, `agent_id`, `run_id`, and an estimated `cost_usd` so you can see how
  much each model is spending. View with `swarm cost` or `/cost` in Discord.
- **Discord — both directions:**
  - **Outbound webhook**: `swarm alert-test`, signal-accepted alerts, **trade-opened
    / trade-closed alerts (with reflection summary inline)**.
  - **Inbound bot**: `swarm discord` —
    `/status` `/signals` `/tick` `/news` `/agents` `/cost` `/reflections`
    `/paper-buy` `/paper-sell`. **`swarm notify "..."`** connects briefly with the bot
    token + channel id — no webhook required.
- **Memory layers**:
  - **L1 Episodic** — every event in SQLite.
  - **L2 Semantic** — embeddings (HashEmbedder stub or OpenAI) + brute-force cosine
    top-k retrieval. Indexed automatically: news, theses, reflections.
  - **L3 Procedural** — SQL views (`v_winrate_by_horizon`, `v_recent_drawdown`,
    `v_agent_activity`, **`v_cost_by_model`**, **`v_cost_daily`**, …) folded into
    agent prompts as base-rate stats and surfaced via the CLI / bot.
  - **L4 Reflective** — Reflector agent **auto-runs** on every closed trade and the
    summary is indexed into L2 for future retrieval.

## Why this exists

Sitting in front of a screen analyzing news + charts is not a good use of a working
day. This project automates the boring 90% (ingestion, summarization, journalling,
paper trading, performance tracking) and leaves *do I click buy?* to the human.

Every external dependency (market data, news, broker, LLM) sits behind an interface
so it can be swapped via config without touching application code.

## Architecture (1-page view)

```
                       config.toml (pick providers + agent backend)
                              │
                              ▼
   APScheduler ──► Daemon ──► Providers (MarketData / News / Broker)
                     │              │
                     │      close-due (horizon) ──► paper exit + Reflector
                     │              ▼
                     │           SQLite journal  ◄────── trade outcomes
                     │              ▲                       (Reflector)
                     │              │
                     ▼              │
              Bridge (one of):
                ├─ stub       (offline, deterministic)
                ├─ sdk        (@cursor/sdk via Node subprocess)
                └─ cli        (cursor-agent subprocess)
                     │
                     ▼
              Short-lived agents per tick:
                Scout → Analyst → Critic → Risk → optional paper BUY/SELL
                          ▲
                          │ retrieves past similar reflections + base-rate stats
```

## Quick start (offline, no keys, no Node)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .

Copy-Item config.example.toml config.toml
Copy-Item .env.example .env

python -m swarm doctor
python -m swarm fetch AAPL --days 60
python -m swarm tick AAPL
python -m swarm tick                    # all watchlist symbols
python -m swarm discovery-preview --json # print raw (ticker, source_tag) pairs
python -m swarm pm-run                  # run one portfolio-manager cycle (paper rotate)
python -m swarm why AAPL --limit 12     # inspect stored agent reasoning from SQLite
python -m swarm agents                  # audit-trail summary
python -m swarm cost --days 7           # token + $ usage by model
python -m swarm dashboard               # writes data/reports/dashboard.html
python -m swarm alert-test              # Discord webhook smoke test
python -m swarm notify "Ping"           # Discord bot ping (needs channel env)
python -m swarm discord                 # optional: slash-command bot
python -m swarm daemon                  # scheduler only — blocking, Ctrl+C to stop
python -m swarm serve                   # daemon + Discord bot (recommended AFK paper)
```

The default `agents.backend = "auto"` picks the offline `stub` until you opt into a
real backend (see below). `swarm tick AAPL` will print a panel with side, confidence,
horizon, bull/bear, critic delta, and risk verdict — all heuristic, all schema-correct.

## Turning on the Cursor SDK backend

This is the recommended real backend: better diagnostics than scraping the CLI, and the
Node shim uses **`Agent.create`** then **`send` + `run.wait`** so each journal row gets
 **`agent_id`** / **`run_id`** alongside the validated JSON reply.

```powershell
# 1. Build the Node bridge (one-time)
cd agents-bridge
npm install
npm run build
cd ..

# 2. Add your key to .env
#   CURSOR_API_KEY=cursor_...

# 3. Either let auto-detection pick it up, or force it:
#   In config.toml:
#     [agents]
#     backend = "sdk"
#     model = "composer-2"  # local runtime needs a concrete model id
python -m swarm doctor       # confirms agents.backend resolves to "sdk"
python -m swarm tick AAPL    # now uses real LLM
```

## Turning on the `cursor-agent` CLI backend

Simpler — no Node toolchain — but slightly more brittle (we parse the last JSON
object out of stdout). Use this if you prefer.

```powershell
# 1. Make sure `cursor-agent` is on PATH and CURSOR_API_KEY is in .env
# 2. In config.toml, [agents] backend = "cli"
#    If your version uses different flags, override:
#    cli_binary = "cursor-agent --print"
python -m swarm doctor
python -m swarm tick AAPL
```

## Discord alerts

Use a **Discord webhook**, not a bot token, for outbound notifications. Webhooks are
simpler and safer for a daemon: no gateway process, no slash-command sync, no
long-lived bot session. Your older `G:\Investing\alpha_starter` project is useful for
Discord message formatting ideas, but this system only needs a webhook for alerts.

```powershell
# In Discord:
# Server Settings -> Integrations -> Webhooks -> New Webhook -> Copy Webhook URL

# In .env:
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...

# Optional: mention yourself on accepted signals
DISCORD_MENTION_USER_ID=123456789012345678

python -m swarm alert-test
python -m swarm tick SHOP.TO
```

Config lives under `[alerts]` in `config.toml`:

```toml
[alerts]
enabled       = true
provider      = "discord"
accepted_only = true
```

`accepted_only=true` means Discord only gets signals that pass the Risk agent.
Everything else is still logged to `signals` and `agent_runs`.

When `agents.auto_open_paper=true`, the daemon can open paper trades automatically;
Discord also receives embeds when a **trade opens** and when a **trade closes** (horizon expiry or future stop/target flows). Closed-trade alerts optionally include an inline **reflection** summary produced by the Reflector agent after the exit fill.

### Discord slash-command bot (optional inbound control)

Separate from webhooks — this is `python -m swarm discord`, a normal bot process that answers slash commands (`/status`, `/signals`, `/tick`, `/news`, `/cost`, `/reflections`, `/paper-buy`, `/paper-sell`, …). **`/news TICKER`** shows cached headlines from SQLite; set **`refresh: True`** on that slash option to ingest the latest Finnhub **`/company-news`** for that symbol before displaying (needs **`FINNHUB_API_KEY`** and **`providers.news = "finnhub"`**).

1. [Discord Developer Portal](https://discord.com/developers/applications): create application and bot → copy token into `.env` as `DISCORD_BOT_TOKEN`.
2. Invite bot with **`applications.commands`** (and **`bot`** if you want visible presence): OAuth2 URL generator in the portal.
3. Set **`DISCORD_GUILD_ID`** to your server's numeric ID so slash commands sync **instantly** in that guild (global sync can lag ~up to an hour).

Optional: comma-separated **`DISCORD_ALLOWED_USERS`** in `.env` (see `[alerts] discord_bot_allowed_users_env`) restricts who may run `/tick` and `/paper-*`.

**Ping yourself from the terminal (no email, no long-running bot):** set **`DISCORD_NOTIFY_CHANNEL_ID`** to a text-channel snowflake (Developer Mode → right-click channel → Copy Channel ID). The same bot user must be in that server with **Send Messages**. Then:

```powershell
python -m swarm notify Cursor job finished — M6 done
```

If **`DISCORD_MENTION_USER_ID`** is set, the message is prefixed with `<@id>` so you get a normal Discord ping. Use **`--no-mention`** to post without pinging. This is the intended channel for “I’m done / here’s the summary” when you’re AFK.

Note: Discord does not expose Cursor's internal "conversation chat ids" via the webhook or bot APIs. We store what *is* reproducible server-side — **`agent_id`** and **`run_id`** returned by `@cursor/sdk` — on each `agent_runs` row for correlating spends with Cursor's dashboards.

## News (Finnhub)

Default in `config.example.toml` is `providers.news = "finnhub"`. Put a free key in `.env`:

```powershell
# https://finnhub.io/register
FINNHUB_API_KEY=cu_xxxxxxxxxxxx
```

Daemon job `news` pulls `/company-news` per watchlist symbol and caches into SQLite; embeddings are refreshed for headline text automatically.

Set `providers.news = "none"` to skip news entirely (agents still run on price + cached history).

## Ticker discovery (optional)

When **`[discovery].enabled = true`**, the daemon runs a **`discovery`** job on a timer,
writes candidates into SQLite (`discovery_candidates`), prunes stale rows, and **merges**
those tickers into the **effective** watchlist used for price refresh and news (alongside
your static **`watchlist`**, capped by **`merge_limit`**, TTL **`ttl_hours`**).

- **Finnhub general** — set **`finnhub_general = true`** and keep **`providers.news`**
  as **`finnhub`** or **`finnhub_agg`** so related symbols from Finnhub’s general **`/news`**
  feed are harvested.
- **Reddit** — configure **`reddit_subs`** (plain names or `reddit.com/r/...` URLs). Reddit
  may respond with **403** if the **`User-Agent`** looks like a default script; override
  **`reddit_user_agent`** in TOML if needed.
- **RSS** — list URLs under **`rss_feeds`**; symbols are picked from **`$TICKER`**-style
  tokens and ALLCAPS words, then filtered with the same **`clean_ticker`** rules as the rest
  of the app.

`python -m swarm doctor` prints a one-line discovery summary next to Finnhub and watchlist.

## Portfolio manager (rotation + sizing)

When **`[portfolio].enabled = true`** (default), the daemon runs the normal per-ticker
pipeline (Scout → Analyst → Critic → Risk) to create candidate signals, then runs a
**portfolio-manager (PM)** step that can **rotate** the book:

- **close** an existing open trade to free risk/cash
- **open** a stronger new trade (paper market order)

All PM decisions are stored in SQLite under `agent_runs` with `role="pm"`, so you can audit
exactly why it opened/closed something via **`python -m swarm why TICKER`**.

Deterministic execution overlays (fund-style guardrails):

- **drawdown circuit breaker**: pauses new opens if drawdown over recent snapshots breaches `pause_on_drawdown_pct`
- **volatility-target sizing**: caps per-name size using 20d realized vol and `target_vol_20d_pct`
- **per-name cap**: `max_position_pct` of equity
- **correlation cap**: blocks new opens that are too correlated with existing open trades (`corr_max`)

Deterministic context signals (fed to all agents as numbers, not vibes):

- **news sentiment**: tiny lexicon score over recent headlines (`features.news_sentiment`)
- **news velocity**: headline counts over 24h/72h (`features.news_velocity`)
- **discovery hype**: mention counts + source tags from `discovery_candidates` (`features.discovery`)
- **pump/dump risk**: boolean heuristic combining high vol + volume spike + hype + low-news (`features.pump_dump_risk`)

One-shot run (without starting the scheduler): **`python -m swarm pm-run`**.

## Token usage & spend (estimated)

Cursor's local SDK does not yet emit per-call token counts in the subprocess response, so **`tokens_in` / `tokens_out`** are computed from UTF-16 character lengths (≈tokens / 4) on the bridged payload and assistant JSON. **`cost_usd`** uses a conservative static rate sheet in [`swarm/costs.py`](swarm/costs.py); treat aggregates as directional, not invoicing‑grade.

```powershell
python -m swarm agents   # rolls up tokens + dollars by role / backend (from SQLite views)
python -m swarm cost     # by model/backend + rolling daily totals
```

The journal stores **`tokens_estimated`** (always `true` today), **`agent_id`**, **`run_id`**, and resolves **`model`** to the SDK model id (`composer-2`, `default`, …).

## Memory: how "the system learns"

Be wary of vendors selling self-learning AI. Useful "learning" at this scale is
**four boring layers stacked**, not online weight updates:

| Layer | What it is | Where |
|---|---|---|
| L1 Episodic | every event: bar, news, signal, order, fill, snapshot | SQLite |
| L2 Semantic | embeddings of theses, news, reflections | `embeddings` table; cosine top-k |
| L3 Procedural | computed stats: win rate by horizon / ticker, drawdown | SQL views in `schema.sql` |
| L4 Reflective | LLM-written postmortems after closed trades | `reflections` table + L2 indexed |

`build_context(symbol)` queries all four layers before each analyst tick and stuffs
the result into the prompt as structured JSON. The Critic agent is required to cite
at least one prior reflection or stat row when adjusting confidence — that's the
discipline that keeps "memory" from being decoration.

Embeddings start with a deterministic **HashEmbedder** stub so the system runs offline.
Set `agents.embedding_model = "openai:text-embedding-3-small"` and `OPENAI_API_KEY` in
`.env` to upgrade in place — same retrieval code, real semantic quality.

## Milestones

| # | Goal | Status |
|---|------|--------|
| M1 | Foundation: data + paper broker + journal + CLI | done |
| **M2** | **Agent pipeline + Bridge (stub/SDK/CLI) + memory layers + daemon** | **done** |
| **M3** | **Finnhub news**, **daemon auto-close at horizon**, **Reflector on close**, **Discord trade alerts + slash bot**, **token/cost journaling** | **done** |
| M4 | News aggregator (multiple sources), richer Curator meta-rules agent | pending |
| M5 | Real paper brokers (Alpaca, IBKR) behind the same Broker interface | pending |
| M6 | Performance dashboard (hit rate, drawdown, P&L by sector/source) | pending |

## Design principles

1. **Boring scheduler, smart agents.** The daemon is a cron loop. Intelligence lives
   in short, bounded, schema-validated LLM calls — never in a long-running agent.
2. **Adapters everywhere.** Market data, news, broker, LLM bridge are interfaces.
   Swapping is a config change.
3. **Asset-class-agnostic core.** Symbols carry `asset_class` and `currency`, so
   crypto / FX / futures slot in as new adapters.
4. **Journal as ground truth.** Every signal, agent run, fill, and outcome is
   appended to SQLite. "The bot is learning" must always cash out as
   "the bot is querying its journal."
5. **Paper-first execution.** The system can auto-execute, but only against paper
   brokers (local sim or Alpaca paper). Real-money execution remains gated behind
   explicit human confirmation.
6. **Stub-first.** Every external dependency has an offline-capable stub so the
   loop runs end-to-end without API keys. Real backends are upgrades, not gates.

## Repo layout

```
trading-swarm/
├── README.md
├── pyproject.toml / requirements.txt
├── config.example.toml          # providers, agent backend, daemon intervals
├── .env.example                 # API keys (only needed for real backends)
├── agents-bridge/               # tiny TS package — Cursor SDK shim
│   ├── package.json
│   ├── tsconfig.json
│   └── src/run.ts               # stdin JSON -> Agent.create/send/wait -> stdout JSON
└── swarm/
    ├── core.py                  # dataclasses (Symbol, Bar, Order, Position, ...)
    ├── config.py                # TOML loader → Config
    ├── cli.py                   # tick, daemon, agents, cost, discord, alert-test, ...
    ├── daemon.py                # APScheduler loop + horizon close job
    ├── discord_bot.py          # optional slash-command bot (discord.py)
    ├── costs.py                 # model rate card + estimated token-cost math
    ├── providers/               # yfinance_data, finnhub_news, paper_broker, registry
    ├── agents/                  # Bridge + orchestrator + prompts + schemas
    │   ├── bridge.py
    │   ├── bridge_stub.py
    │   ├── bridge_sdk.py
    │   ├── bridge_cli.py
    │   ├── prompts.py
    │   ├── schemas.py
    │   └── orchestrator.py
    └── storage/
        ├── schema.sql           # + agent_runs, reflections, embeddings, views
        ├── journal.py
        ├── embeddings.py        # Embedder interface + HashEmbedder + cosine top-k
        └── stats.py             # helpers over the SQL views
```

## License

Personal project, no license declared. Treat as private until that changes.
