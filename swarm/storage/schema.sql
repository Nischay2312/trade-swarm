-- trading-swarm SQLite schema.
--
-- Append-only where it matters (signals, fills, snapshots, agent_runs,
-- reflections), idempotent where we cache (bars, news, positions). Run on
-- every ``Journal()`` open; all CREATEs are IF NOT EXISTS so adding new
-- tables is non-destructive.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- Watchlist — symbols the daemon tracks. Mirrors config.toml at runtime.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS watchlist (
    ticker      TEXT NOT NULL,
    exchange    TEXT NOT NULL DEFAULT '',
    asset_class TEXT NOT NULL DEFAULT 'equity',
    currency    TEXT NOT NULL DEFAULT 'USD',
    added_ts    TEXT NOT NULL,
    PRIMARY KEY (ticker, exchange)
);

-- ---------------------------------------------------------------------------
-- Bars cache — provider-agnostic.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bars (
    ticker     TEXT NOT NULL,
    exchange   TEXT NOT NULL DEFAULT '',
    timeframe  TEXT NOT NULL,
    ts         TEXT NOT NULL,                  -- ISO-8601 UTC, bar open time
    open       REAL NOT NULL,
    high       REAL NOT NULL,
    low        REAL NOT NULL,
    close      REAL NOT NULL,
    volume     REAL NOT NULL,
    provider   TEXT NOT NULL,
    PRIMARY KEY (ticker, exchange, timeframe, ts)
);
CREATE INDEX IF NOT EXISTS idx_bars_ticker_ts
    ON bars (ticker, exchange, ts DESC);

-- ---------------------------------------------------------------------------
-- News.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS news (
    source     TEXT NOT NULL,
    article_id TEXT NOT NULL,
    ts         TEXT NOT NULL,
    title      TEXT NOT NULL,
    url        TEXT NOT NULL,
    summary    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source, article_id)
);
CREATE INDEX IF NOT EXISTS idx_news_ts ON news (ts DESC);

CREATE TABLE IF NOT EXISTS news_tickers (
    source     TEXT NOT NULL,
    article_id TEXT NOT NULL,
    ticker     TEXT NOT NULL,
    PRIMARY KEY (source, article_id, ticker),
    FOREIGN KEY (source, article_id) REFERENCES news(source, article_id)
        ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_news_tickers_ticker
    ON news_tickers (ticker);

-- ---------------------------------------------------------------------------
-- Discovery — ticker candidates from news/social/RSS; daemon merges with watchlist.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS discovery_candidates (
    ticker        TEXT PRIMARY KEY,
    first_seen_ts TEXT NOT NULL,
    last_seen_ts  TEXT NOT NULL,
    mentions      INTEGER NOT NULL DEFAULT 1,
    source_tags   TEXT NOT NULL DEFAULT ''
);

-- ---------------------------------------------------------------------------
-- Signals — agent suggestions. Append-only.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS signals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    exchange      TEXT NOT NULL DEFAULT '',
    side          TEXT NOT NULL,                  -- buy | sell | watch
    confidence    REAL,
    horizon       TEXT,                            -- intraday | swing | position
    thesis        TEXT,
    payload_json  TEXT NOT NULL,
    agent         TEXT NOT NULL DEFAULT 'unknown',
    accepted      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_signals_ticker_ts
    ON signals (ticker, ts DESC);

-- ---------------------------------------------------------------------------
-- Orders + fills.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orders (
    client_id        TEXT PRIMARY KEY,
    broker_order_id  TEXT,
    ticker           TEXT NOT NULL,
    exchange         TEXT NOT NULL DEFAULT '',
    side             TEXT NOT NULL,
    type             TEXT NOT NULL,
    qty              REAL NOT NULL,
    limit_price      REAL,
    status           TEXT NOT NULL,
    submitted_at     TEXT NOT NULL,
    filled_at        TEXT,
    avg_fill_price   REAL,
    signal_id        INTEGER,
    FOREIGN KEY (signal_id) REFERENCES signals(id)
);
CREATE INDEX IF NOT EXISTS idx_orders_status_ts
    ON orders (status, submitted_at DESC);

CREATE TABLE IF NOT EXISTS fills (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_client_id TEXT NOT NULL,
    ticker         TEXT NOT NULL,
    exchange       TEXT NOT NULL DEFAULT '',
    side           TEXT NOT NULL,
    qty            REAL NOT NULL,
    price          REAL NOT NULL,
    fee            REAL NOT NULL DEFAULT 0,
    ts             TEXT NOT NULL,
    FOREIGN KEY (order_client_id) REFERENCES orders(client_id)
);
CREATE INDEX IF NOT EXISTS idx_fills_ticker_ts
    ON fills (ticker, ts DESC);

-- ---------------------------------------------------------------------------
-- Account snapshots — periodic mark-to-market.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS account_snapshots (
    ts        TEXT PRIMARY KEY,
    cash      REAL NOT NULL,
    equity    REAL NOT NULL,
    currency  TEXT NOT NULL DEFAULT 'USD'
);

-- ---------------------------------------------------------------------------
-- Agent runs — audit trail of every LLM invocation. One row per call,
-- regardless of backend (stub / sdk / cli). This is what makes the loop
-- replayable: prompts in, structured output out, latency, errors, all
-- searchable from SQL.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS agent_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             TEXT NOT NULL,
    role           TEXT NOT NULL,           -- scout | analyst | critic | risk | reflector | curator
    backend        TEXT NOT NULL,           -- stub | sdk | cli
    model          TEXT,
    ticker         TEXT,
    exchange       TEXT,
    request_json   TEXT NOT NULL,
    response_json  TEXT,
    status         TEXT NOT NULL,           -- ok | error | invalid_json | timeout
    error_msg      TEXT,
    latency_ms     INTEGER,
    cost_usd       REAL,
    signal_id      INTEGER,
    tokens_in      INTEGER,                 -- estimated unless tokens_estimated=0
    tokens_out     INTEGER,
    tokens_estimated INTEGER NOT NULL DEFAULT 1,
    agent_id       TEXT,                    -- Cursor agent.agentId, when available
    run_id         TEXT,                    -- Cursor run.id, when available
    FOREIGN KEY (signal_id) REFERENCES signals(id)
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_role_ts
    ON agent_runs (role, ts DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_ticker_ts
    ON agent_runs (ticker, ts DESC);
-- Indexes on tokens / run_id / agent_id are created in Journal._migrate()
-- because those columns may be added by ALTER TABLE on older DBs.

-- ---------------------------------------------------------------------------
-- Trades — link an opening order/fill to its closing order/fill, store
-- realized P&L. Populated by the daemon (auto-close at horizon, stop-loss)
-- or by manual paper-sell with --close-signal SIGNAL_ID.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS trades (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id          INTEGER,
    ticker             TEXT NOT NULL,
    exchange           TEXT NOT NULL DEFAULT '',
    side               TEXT NOT NULL,        -- side of the opening order
    qty                REAL NOT NULL,
    open_order_cid     TEXT NOT NULL,
    close_order_cid    TEXT,
    opened_at          TEXT NOT NULL,
    closed_at          TEXT,
    avg_open_price     REAL NOT NULL,
    avg_close_price    REAL,
    realized_pnl       REAL,
    realized_pnl_pct   REAL,
    horizon            TEXT,
    stop_price         REAL,                  -- optional protective stop (absolute price)
    take_profit_price  REAL,                  -- optional take-profit (absolute price)
    closed_reason      TEXT,                  -- horizon | stop | take_profit | manual | reverse
    FOREIGN KEY (signal_id) REFERENCES signals(id),
    FOREIGN KEY (open_order_cid) REFERENCES orders(client_id),
    FOREIGN KEY (close_order_cid) REFERENCES orders(client_id)
);
CREATE INDEX IF NOT EXISTS idx_trades_signal ON trades (signal_id);
CREATE INDEX IF NOT EXISTS idx_trades_ticker_open ON trades (ticker, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_trades_closed ON trades (closed_at DESC);

-- ---------------------------------------------------------------------------
-- Reflections — postmortems written by the Reflector agent after a trade
-- closes. ``tags_json`` lets the Curator agent later promote recurring
-- tags into hard rules without a schema migration.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reflections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    trade_id    INTEGER,
    signal_id   INTEGER,
    ticker      TEXT,
    exchange    TEXT,
    pnl         REAL,
    pnl_pct     REAL,
    tags_json   TEXT NOT NULL DEFAULT '[]',
    note_text   TEXT NOT NULL,
    FOREIGN KEY (trade_id) REFERENCES trades(id),
    FOREIGN KEY (signal_id) REFERENCES signals(id)
);
CREATE INDEX IF NOT EXISTS idx_reflections_ts
    ON reflections (ts DESC);
CREATE INDEX IF NOT EXISTS idx_reflections_ticker_ts
    ON reflections (ticker, ts DESC);

-- ---------------------------------------------------------------------------
-- Embeddings — polymorphic vector store. ``ref_kind`` says what the row
-- points at (news/thesis/reflection/note); ``ref_id`` is a string so we
-- can reference both INTEGER and (source, article_id)-shaped keys.
-- Vectors are stored as raw float32 BLOBs to keep the file format simple
-- and dependency-free; cosine search is brute-force in Python — fast
-- enough for personal-bot scale (tens of thousands of rows).
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS embeddings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    ref_kind    TEXT NOT NULL,    -- news | thesis | reflection | note
    ref_id      TEXT NOT NULL,
    text        TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    model       TEXT NOT NULL,    -- "hash-stub" | "openai:text-embedding-3-small" | ...
    vector      BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_embeddings_kind_ref
    ON embeddings (ref_kind, ref_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_kind_ts
    ON embeddings (ref_kind, ts DESC);

-- ---------------------------------------------------------------------------
-- Views — derived stats agents can pull cheaply.
--
-- IMPORTANT: these must be concurrency-safe. The daemon can open multiple
-- SQLite connections across threads; `DROP VIEW` + `CREATE VIEW` can race and
-- cause "view already exists" errors. Use `IF NOT EXISTS` to keep schema init
-- idempotent under concurrency.
-- ---------------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_winrate_by_horizon AS
    SELECT
        COALESCE(horizon, 'unknown')                  AS horizon,
        COUNT(*)                                       AS trades,
        SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
        SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) AS losses,
        ROUND(AVG(realized_pnl), 4)                   AS avg_pnl,
        ROUND(AVG(realized_pnl_pct), 4)               AS avg_pnl_pct
    FROM trades
    WHERE closed_at IS NOT NULL
    GROUP BY COALESCE(horizon, 'unknown');

CREATE VIEW IF NOT EXISTS v_winrate_by_ticker AS
    SELECT
        ticker,
        COUNT(*)                                       AS trades,
        SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
        SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) AS losses,
        ROUND(AVG(realized_pnl_pct), 4)               AS avg_pnl_pct
    FROM trades
    WHERE closed_at IS NOT NULL
    GROUP BY ticker;

CREATE VIEW IF NOT EXISTS v_recent_drawdown AS
    WITH peaks AS (
        SELECT ts, equity,
               MAX(equity) OVER (ORDER BY ts ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS peak
        FROM account_snapshots
    )
    SELECT ts, equity, peak,
           ROUND((equity - peak) / NULLIF(peak, 0), 6) AS drawdown_pct
    FROM peaks
    ORDER BY ts DESC;

-- v_agent_activity + the cost views (v_cost_by_model, v_cost_by_role,
-- v_cost_daily) reference tokens_in / tokens_out / cost_usd, all of which
-- can be added to ``agent_runs`` by the ``Journal._migrate`` helper on
-- older databases. To keep things robust whether or not the migration has
-- run yet, those views are created from Python after the migration step.
