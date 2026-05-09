"""SQLite-backed journal.

Wraps the schema in ``schema.sql`` with a small, intention-revealing API.
The Journal is process-local and synchronous; SQLite in WAL mode + a
re-entrant lock is enough for personal-bot scale. If we ever need a
networked DB, only this module changes.

The journal is the **single source of truth** for everything the daemon
does. Bars, news, signals, agent_runs, fills, trades, reflections, and
embeddings all flow through here.
"""

from __future__ import annotations

import json
import sqlite3
import struct
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from swarm.core import (
    AccountSnapshot,
    Bar,
    Fill,
    NewsItem,
    Order,
    Symbol,
    Timeframe,
)


_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


# ---------------------------------------------------------------------------
# Time + vector helpers
# ---------------------------------------------------------------------------


def _utc_iso(ts: datetime) -> str:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat()


def _from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _vector_to_blob(vec: Sequence[float]) -> bytes:
    """Pack a float vector into a flat float32 BLOB. Compact, dependency-free,
    round-trips perfectly with ``_blob_to_vector``.
    """
    return struct.pack(f"{len(vec)}f", *(float(x) for x in vec))


def _blob_to_vector(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"{n}f", blob))


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


class Journal:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = db_path
        self._conn = sqlite3.connect(
            str(db_path),
            check_same_thread=False,
            isolation_level=None,  # autocommit; we manage transactions manually
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._init_schema()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _init_schema(self) -> None:
        sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        with self._lock:
            self._conn.executescript(sql)
        self._migrate()

    # Lightweight, idempotent column additions + view rebuilds for forward
    # compatibility. Old DBs created before a column existed will get it
    # ALTER'd in here; new DBs already have it from CREATE TABLE so the
    # ALTER is a no-op. The cost-tracking views reference tokens_in/out and
    # so are created here, *after* the columns are guaranteed to exist —
    # putting them in schema.sql would race against the migration on legacy
    # databases.
    def _migrate(self) -> None:
        new_columns: list[tuple[str, str, str]] = [
            ("trades", "stop_price", "REAL"),
            ("trades", "take_profit_price", "REAL"),
            ("agent_runs", "tokens_in", "INTEGER"),
            ("agent_runs", "tokens_out", "INTEGER"),
            ("agent_runs", "tokens_estimated", "INTEGER NOT NULL DEFAULT 1"),
            ("agent_runs", "agent_id", "TEXT"),
            ("agent_runs", "run_id", "TEXT"),
        ]
        with self._lock:
            for table, col, decl in new_columns:
                cur = self._conn.execute(f"PRAGMA table_info({table})")
                existing = {row[1] for row in cur.fetchall()}
                if col in existing:
                    continue
                try:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                except sqlite3.OperationalError:
                    pass

            for stmt in (
                "CREATE INDEX IF NOT EXISTS idx_agent_runs_run_id "
                " ON agent_runs (run_id)",
                "CREATE INDEX IF NOT EXISTS idx_agent_runs_agent_id "
                " ON agent_runs (agent_id)",
                "DROP VIEW IF EXISTS v_agent_activity",
                """
                CREATE VIEW v_agent_activity AS
                    SELECT
                        role,
                        backend,
                        COUNT(*)                                          AS calls,
                        SUM(CASE WHEN status='ok'    THEN 1 ELSE 0 END)   AS ok,
                        SUM(CASE WHEN status='error' THEN 1 ELSE 0 END)   AS errors,
                        ROUND(AVG(latency_ms), 1)                         AS avg_latency_ms,
                        ROUND(SUM(COALESCE(cost_usd, 0)), 4)              AS total_cost_usd,
                        SUM(COALESCE(tokens_in, 0))                       AS tokens_in,
                        SUM(COALESCE(tokens_out, 0))                      AS tokens_out,
                        MAX(ts)                                           AS last_call_ts
                    FROM agent_runs
                    GROUP BY role, backend
                """,
                "DROP VIEW IF EXISTS v_cost_by_model",
                """
                CREATE VIEW v_cost_by_model AS
                    SELECT
                        COALESCE(model, '(unknown)')                   AS model,
                        backend,
                        COUNT(*)                                       AS calls,
                        SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END)   AS ok,
                        SUM(COALESCE(tokens_in, 0))                    AS tokens_in,
                        SUM(COALESCE(tokens_out, 0))                   AS tokens_out,
                        ROUND(SUM(COALESCE(cost_usd, 0)), 6)           AS cost_usd,
                        MAX(ts)                                        AS last_call_ts
                    FROM agent_runs
                    GROUP BY COALESCE(model, '(unknown)'), backend
                """,
                "DROP VIEW IF EXISTS v_cost_by_role",
                """
                CREATE VIEW v_cost_by_role AS
                    SELECT
                        role,
                        backend,
                        COUNT(*)                                       AS calls,
                        SUM(COALESCE(tokens_in, 0))                    AS tokens_in,
                        SUM(COALESCE(tokens_out, 0))                   AS tokens_out,
                        ROUND(SUM(COALESCE(cost_usd, 0)), 6)           AS cost_usd
                    FROM agent_runs
                    GROUP BY role, backend
                """,
                "DROP VIEW IF EXISTS v_cost_daily",
                """
                CREATE VIEW v_cost_daily AS
                    SELECT
                        substr(ts, 1, 10)                              AS day,
                        COUNT(*)                                       AS calls,
                        SUM(COALESCE(tokens_in, 0))                    AS tokens_in,
                        SUM(COALESCE(tokens_out, 0))                   AS tokens_out,
                        ROUND(SUM(COALESCE(cost_usd, 0)), 6)           AS cost_usd
                    FROM agent_runs
                    GROUP BY substr(ts, 1, 10)
                """,
            ):
                try:
                    self._conn.execute(stmt)
                except sqlite3.OperationalError:
                    pass

            try:
                self._conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS discovery_candidates (
                        ticker        TEXT PRIMARY KEY,
                        first_seen_ts TEXT NOT NULL,
                        last_seen_ts  TEXT NOT NULL,
                        mentions      INTEGER NOT NULL DEFAULT 1,
                        source_tags   TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
            except sqlite3.OperationalError:
                pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Journal":  # pragma: no cover - convenience
        return self

    def __exit__(self, *_exc) -> None:  # pragma: no cover - convenience
        self.close()

    # ------------------------------------------------------------------
    # Watchlist
    # ------------------------------------------------------------------

    def sync_watchlist(self, symbols: Iterable[Symbol]) -> None:
        rows = [
            (
                s.ticker,
                s.exchange,
                s.asset_class.value,
                s.currency,
                _utc_iso(datetime.now(timezone.utc)),
            )
            for s in symbols
        ]
        with self._lock:
            self._conn.execute("BEGIN")
            self._conn.execute("DELETE FROM watchlist")
            self._conn.executemany(
                "INSERT INTO watchlist (ticker, exchange, asset_class, currency, added_ts) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            self._conn.execute("COMMIT")

    def get_watchlist(self) -> list[Symbol]:
        from swarm.core import AssetClass

        with self._lock:
            cur = self._conn.execute(
                "SELECT ticker, exchange, asset_class, currency FROM watchlist "
                "ORDER BY ticker"
            )
            rows = cur.fetchall()
        out: list[Symbol] = []
        for r in rows:
            try:
                ac = AssetClass(r["asset_class"])
            except ValueError:
                ac = AssetClass.EQUITY
            out.append(
                Symbol(
                    ticker=r["ticker"],
                    exchange=r["exchange"] or "",
                    asset_class=ac,
                    currency=r["currency"] or "USD",
                )
            )
        return out

    # ------------------------------------------------------------------
    # Discovery — merge with config watchlist inside the daemon
    # ------------------------------------------------------------------

    def bump_discovery_candidates(self, pairs: Iterable[tuple[str, str]]) -> None:
        """Increment or insert ticker rows. ``pairs`` are (TICKER, source_tag)."""
        now = datetime.now(timezone.utc)
        now_s = _utc_iso(now)
        with self._lock:
            for tic, tag in pairs:
                tic = str(tic).strip().upper().lstrip("$")
                tag = str(tag).strip()[:64]
                if len(tic) < 2:
                    continue
                cur = self._conn.execute(
                    "SELECT mentions, source_tags FROM discovery_candidates WHERE ticker = ?",
                    (tic,),
                )
                row = cur.fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO discovery_candidates "
                        "(ticker, first_seen_ts, last_seen_ts, mentions, source_tags) "
                        "VALUES (?, ?, ?, 1, ?)",
                        (tic, now_s, now_s, tag),
                    )
                else:
                    mentions = int(row["mentions"]) + 1
                    prev_tags = row["source_tags"] or ""
                    parts = [p for p in prev_tags.split(",") if p.strip()]
                    if tag and tag not in parts:
                        parts.append(tag)
                    tags_s = ",".join(parts[:12])
                    self._conn.execute(
                        "UPDATE discovery_candidates SET last_seen_ts=?, mentions=?, "
                        "source_tags=? WHERE ticker=?",
                        (now_s, mentions, tags_s, tic),
                    )

    def prune_discovery_candidates(self, *, older_than_hours: int) -> int:
        """Drop rows stale by ``last_seen_ts``. Returns rows deleted."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, older_than_hours))
        cut_s = _utc_iso(cutoff)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM discovery_candidates WHERE last_seen_ts < ?",
                (cut_s,),
            )
            return cur.rowcount or 0

    def list_discovery_tickers(self, *, limit: int = 40, max_age_hours: int = 72) -> list[str]:
        """Higher ``mentions`` first, then recency."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, max_age_hours))
        cut_s = _utc_iso(cutoff)
        with self._lock:
            cur = self._conn.execute(
                "SELECT ticker FROM discovery_candidates WHERE last_seen_ts >= ? "
                "ORDER BY mentions DESC, last_seen_ts DESC LIMIT ?",
                (cut_s, limit),
            )
            return [str(r["ticker"]) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Bars
    # ------------------------------------------------------------------

    def upsert_bars(self, bars: Iterable[Bar], provider: str) -> int:
        rows = [
            (
                b.symbol.ticker,
                b.symbol.exchange,
                b.timeframe.value,
                _utc_iso(b.ts),
                b.open,
                b.high,
                b.low,
                b.close,
                b.volume,
                provider,
            )
            for b in bars
        ]
        if not rows:
            return 0
        with self._lock:
            cur = self._conn.executemany(
                "INSERT OR REPLACE INTO bars "
                "(ticker, exchange, timeframe, ts, open, high, low, close, volume, provider) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            return cur.rowcount or len(rows)

    def latest_bar(
        self, symbol: Symbol, timeframe: Timeframe = Timeframe.D1
    ) -> Optional[Bar]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, open, high, low, close, volume FROM bars "
                "WHERE ticker=? AND exchange=? AND timeframe=? "
                "ORDER BY ts DESC LIMIT 1",
                (symbol.ticker, symbol.exchange, timeframe.value),
            )
            r = cur.fetchone()
        if not r:
            return None
        return Bar(
            symbol=symbol,
            ts=_from_iso(r["ts"]),
            open=r["open"],
            high=r["high"],
            low=r["low"],
            close=r["close"],
            volume=r["volume"],
            timeframe=timeframe,
        )

    def recent_bars(
        self,
        symbol: Symbol,
        timeframe: Timeframe = Timeframe.D1,
        limit: int = 60,
    ) -> list[Bar]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, open, high, low, close, volume FROM bars "
                "WHERE ticker=? AND exchange=? AND timeframe=? "
                "ORDER BY ts DESC LIMIT ?",
                (symbol.ticker, symbol.exchange, timeframe.value, limit),
            )
            rows = cur.fetchall()
        bars = [
            Bar(
                symbol=symbol,
                ts=_from_iso(r["ts"]),
                open=r["open"],
                high=r["high"],
                low=r["low"],
                close=r["close"],
                volume=r["volume"],
                timeframe=timeframe,
            )
            for r in rows
        ]
        bars.reverse()  # chronological order
        return bars

    # ------------------------------------------------------------------
    # News
    # ------------------------------------------------------------------

    def upsert_news(self, items: Iterable[NewsItem]) -> int:
        items = list(items)
        if not items:
            return 0
        with self._lock:
            self._conn.execute("BEGIN")
            news_rows = [
                (n.source, n.id, _utc_iso(n.ts), n.title, n.url, n.summary)
                for n in items
            ]
            self._conn.executemany(
                "INSERT OR REPLACE INTO news "
                "(source, article_id, ts, title, url, summary) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                news_rows,
            )
            ticker_rows = [
                (n.source, n.id, t) for n in items for t in n.tickers
            ]
            if ticker_rows:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO news_tickers "
                    "(source, article_id, ticker) VALUES (?, ?, ?)",
                    ticker_rows,
                )
            self._conn.execute("COMMIT")
        return len(items)

    def recent_news_for(
        self, ticker: str, limit: int = 20, since: Optional[datetime] = None
    ) -> list[NewsItem]:
        params: list[Any] = [ticker]
        sql = (
            "SELECT n.source, n.article_id, n.ts, n.title, n.url, n.summary "
            "FROM news n JOIN news_tickers t "
            "  ON n.source = t.source AND n.article_id = t.article_id "
            "WHERE t.ticker = ? "
        )
        if since is not None:
            sql += "AND n.ts >= ? "
            params.append(_utc_iso(since))
        sql += "ORDER BY n.ts DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
        return [
            NewsItem(
                id=r["article_id"],
                ts=_from_iso(r["ts"]),
                title=r["title"],
                url=r["url"],
                source=r["source"],
                summary=r["summary"] or "",
                tickers=(ticker,),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Signals
    # ------------------------------------------------------------------

    def insert_signal(
        self,
        *,
        symbol: Symbol,
        side: str,
        agent: str,
        payload: dict,
        confidence: Optional[float] = None,
        horizon: Optional[str] = None,
        thesis: Optional[str] = None,
        accepted: bool = False,
        ts: Optional[datetime] = None,
    ) -> int:
        ts = ts or datetime.now(timezone.utc)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO signals "
                "(ts, ticker, exchange, side, confidence, horizon, thesis, "
                " payload_json, agent, accepted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _utc_iso(ts),
                    symbol.ticker,
                    symbol.exchange,
                    side,
                    confidence,
                    horizon,
                    thesis,
                    json.dumps(payload),
                    agent,
                    1 if accepted else 0,
                ),
            )
            return int(cur.lastrowid or 0)

    # ------------------------------------------------------------------
    # Orders + fills
    # ------------------------------------------------------------------

    def record_order(self, order: Order, signal_id: Optional[int] = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO orders "
                "(client_id, broker_order_id, ticker, exchange, side, type, qty, "
                " limit_price, status, submitted_at, filled_at, avg_fill_price, signal_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order.client_id,
                    order.broker_order_id,
                    order.symbol.ticker,
                    order.symbol.exchange,
                    order.side.value,
                    order.type.value,
                    order.qty,
                    order.limit_price,
                    order.status.value,
                    _utc_iso(order.submitted_at),
                    _utc_iso(order.filled_at) if order.filled_at else None,
                    order.avg_fill_price,
                    signal_id,
                ),
            )

    def record_fill(self, fill: Fill) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO fills "
                "(order_client_id, ticker, exchange, side, qty, price, fee, ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fill.order_client_id,
                    fill.symbol.ticker,
                    fill.symbol.exchange,
                    fill.side.value,
                    fill.qty,
                    fill.price,
                    fill.fee,
                    _utc_iso(fill.ts),
                ),
            )

    # ------------------------------------------------------------------
    # Trades — opening + closing pair, with realized P&L.
    # ------------------------------------------------------------------

    def open_trade(
        self,
        *,
        signal_id: Optional[int],
        symbol: Symbol,
        side: str,
        qty: float,
        open_order_cid: str,
        avg_open_price: float,
        opened_at: datetime,
        horizon: Optional[str] = None,
        stop_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO trades "
                "(signal_id, ticker, exchange, side, qty, open_order_cid, "
                " opened_at, avg_open_price, horizon, stop_price, take_profit_price) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    signal_id,
                    symbol.ticker,
                    symbol.exchange,
                    side,
                    qty,
                    open_order_cid,
                    _utc_iso(opened_at),
                    avg_open_price,
                    horizon,
                    stop_price,
                    take_profit_price,
                ),
            )
            return int(cur.lastrowid or 0)

    def close_trade(
        self,
        *,
        trade_id: int,
        close_order_cid: str,
        avg_close_price: float,
        closed_at: datetime,
        closed_reason: str,
    ) -> None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT side, qty, avg_open_price FROM trades WHERE id = ?",
                (trade_id,),
            )
            r = cur.fetchone()
            if r is None:
                raise ValueError(f"trade {trade_id} not found")
            side = r["side"]
            qty = float(r["qty"])
            avg_open = float(r["avg_open_price"])

            if side == "buy":
                pnl = (avg_close_price - avg_open) * qty
            else:
                pnl = (avg_open - avg_close_price) * qty
            pnl_pct = (pnl / (avg_open * qty)) if avg_open and qty else 0.0

            self._conn.execute(
                "UPDATE trades SET "
                " close_order_cid = ?, avg_close_price = ?, closed_at = ?, "
                " realized_pnl = ?, realized_pnl_pct = ?, closed_reason = ? "
                "WHERE id = ?",
                (
                    close_order_cid,
                    avg_close_price,
                    _utc_iso(closed_at),
                    pnl,
                    pnl_pct,
                    closed_reason,
                    trade_id,
                ),
            )

    def open_trades(self) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM trades WHERE closed_at IS NULL ORDER BY opened_at"
            )
            return [dict(r) for r in cur.fetchall()]

    def has_open_trade_for(self, symbol: Symbol) -> bool:
        """True if the journal lists an **open** (unclosed) trade for ``symbol``.

        Mirrors broker position semantics so agent context stays consistent when
        the paper broker journal replay is stale or orders live at Alpaca only.
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM trades WHERE ticker = ? AND "
                "COALESCE(exchange, '') = COALESCE(?, '') AND closed_at IS NULL "
                "LIMIT 1",
                (symbol.ticker, symbol.exchange or ""),
            )
            return cur.fetchone() is not None

    # ------------------------------------------------------------------
    # Account snapshots
    # ------------------------------------------------------------------

    def record_snapshot(self, snap: AccountSnapshot) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO account_snapshots "
                "(ts, cash, equity, currency) VALUES (?, ?, ?, ?)",
                (_utc_iso(snap.ts), snap.cash, snap.equity, snap.currency),
            )

    def latest_snapshot(self) -> Optional[AccountSnapshot]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, cash, equity, currency FROM account_snapshots "
                "ORDER BY ts DESC LIMIT 1"
            )
            r = cur.fetchone()
        if not r:
            return None
        return AccountSnapshot(
            ts=_from_iso(r["ts"]),
            cash=r["cash"],
            equity=r["equity"],
            currency=r["currency"],
        )

    # ------------------------------------------------------------------
    # Agent runs (audit trail)
    # ------------------------------------------------------------------

    def record_agent_run(
        self,
        *,
        role: str,
        backend: str,
        request: dict,
        response: Optional[dict],
        status: str,
        ts: Optional[datetime] = None,
        model: Optional[str] = None,
        ticker: Optional[str] = None,
        exchange: Optional[str] = None,
        error_msg: Optional[str] = None,
        latency_ms: Optional[int] = None,
        cost_usd: Optional[float] = None,
        signal_id: Optional[int] = None,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        tokens_estimated: bool = True,
        agent_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> int:
        ts = ts or datetime.now(timezone.utc)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO agent_runs "
                "(ts, role, backend, model, ticker, exchange, request_json, "
                " response_json, status, error_msg, latency_ms, cost_usd, "
                " signal_id, tokens_in, tokens_out, tokens_estimated, "
                " agent_id, run_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _utc_iso(ts),
                    role,
                    backend,
                    model,
                    ticker,
                    exchange,
                    json.dumps(request),
                    json.dumps(response) if response is not None else None,
                    status,
                    error_msg,
                    latency_ms,
                    cost_usd,
                    signal_id,
                    tokens_in,
                    tokens_out,
                    1 if tokens_estimated else 0,
                    agent_id,
                    run_id,
                ),
            )
            return int(cur.lastrowid or 0)

    # ------------------------------------------------------------------
    # Reflections
    # ------------------------------------------------------------------

    def insert_reflection(
        self,
        *,
        trade_id: Optional[int],
        signal_id: Optional[int],
        ticker: Optional[str],
        exchange: Optional[str],
        pnl: Optional[float],
        pnl_pct: Optional[float],
        tags: list[str],
        note_text: str,
        ts: Optional[datetime] = None,
    ) -> int:
        ts = ts or datetime.now(timezone.utc)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO reflections "
                "(ts, trade_id, signal_id, ticker, exchange, pnl, pnl_pct, "
                " tags_json, note_text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    _utc_iso(ts),
                    trade_id,
                    signal_id,
                    ticker,
                    exchange,
                    pnl,
                    pnl_pct,
                    json.dumps(tags),
                    note_text,
                ),
            )
            return int(cur.lastrowid or 0)

    def recent_reflections(self, ticker: Optional[str] = None, limit: int = 20) -> list[dict]:
        with self._lock:
            if ticker:
                cur = self._conn.execute(
                    "SELECT * FROM reflections WHERE ticker = ? "
                    "ORDER BY ts DESC LIMIT ?",
                    (ticker, limit),
                )
            else:
                cur = self._conn.execute(
                    "SELECT * FROM reflections ORDER BY ts DESC LIMIT ?",
                    (limit,),
                )
            return [dict(r) for r in cur.fetchall()]

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------

    def insert_embedding(
        self,
        *,
        ref_kind: str,
        ref_id: str,
        text: str,
        vector: Sequence[float],
        model: str,
        ts: Optional[datetime] = None,
    ) -> int:
        ts = ts or datetime.now(timezone.utc)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO embeddings "
                "(ts, ref_kind, ref_id, text, dim, model, vector) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    _utc_iso(ts),
                    ref_kind,
                    ref_id,
                    text,
                    len(vector),
                    model,
                    _vector_to_blob(vector),
                ),
            )
            return int(cur.lastrowid or 0)

    def all_embeddings(
        self, ref_kind: Optional[str] = None, model: Optional[str] = None
    ) -> list[dict]:
        clauses: list[str] = []
        params: list[Any] = []
        if ref_kind is not None:
            clauses.append("ref_kind = ?")
            params.append(ref_kind)
        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        sql = "SELECT id, ts, ref_kind, ref_id, text, dim, model, vector FROM embeddings"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = cur.fetchall()
        out: list[dict] = []
        for r in rows:
            d = dict(r)
            d["vector"] = _blob_to_vector(d["vector"])
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # Raw escape hatch — for stats / dashboards.
    # ------------------------------------------------------------------

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
