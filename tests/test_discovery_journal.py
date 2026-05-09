from __future__ import annotations

import sqlite3

from swarm.config import Config
from swarm.core import AssetClass, Symbol
from swarm.storage import Journal


def test_discovery_bump_and_list(tmp_path) -> None:
    db = tmp_path / "d.db"
    j = Journal(db)
    try:
        j.bump_discovery_candidates(
            [("NVDA", "test"), ("AMD", "test"), ("NVDA", "test2")]
        )
        tics = j.list_discovery_tickers(limit=10, max_age_hours=168)
        assert "NVDA" in tics and "AMD" in tics
        assert tics.index("NVDA") < tics.index("AMD")  # NVDA mentioned twice
    finally:
        j.close()


def test_discovery_row_shape_documents_stored_metadata(tmp_path) -> None:
    """What you persist per ticker: timestamps, bump count, merged source tags.

    Harvesters produce ``(ticker, source_tag)`` pairs (e.g. ``finnhub_related``,
    ``reddit``, ``rss``); the journal merges tags and increments ``mentions``.
    """
    db = tmp_path / "disc.db"
    j = Journal(db)
    try:
        j.bump_discovery_candidates(
            [
                ("NVDA", "finnhub_related"),
                ("NVDA", "reddit"),
                ("AMD", "rss"),
            ]
        )
    finally:
        j.close()

    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        nv = con.execute(
            "SELECT ticker, mentions, source_tags, first_seen_ts, last_seen_ts "
            "FROM discovery_candidates WHERE ticker = ?",
            ("NVDA",),
        ).fetchone()
        amd = con.execute(
            "SELECT ticker, mentions, source_tags "
            "FROM discovery_candidates WHERE ticker = ?",
            ("AMD",),
        ).fetchone()
    finally:
        con.close()

    assert nv is not None
    assert int(nv["mentions"]) == 2
    tags = nv["source_tags"]
    assert "finnhub_related" in tags and "reddit" in tags
    # Timestamps use one UTC snapshot per :meth:`bump_discovery_candidates` call, so both
    # fields are populated ISO strings even when mentions > 1 in the same batch.
    assert nv["first_seen_ts"] and nv["last_seen_ts"]

    assert amd is not None
    assert int(amd["mentions"]) == 1
    assert amd["source_tags"] == "rss"


def test_effective_watchlist_merges_journal(tmp_path) -> None:
    from swarm import daemon as daemon_mod

    db = tmp_path / "d2.db"
    sym = Symbol("AAPL", "", AssetClass.EQUITY, "USD")

    j = Journal(db)
    j.bump_discovery_candidates([("ZZTEST", "unit")])

    cfg = Config()
    cfg.watchlist = [sym]
    cfg.discovery.enabled = True
    cfg.discovery.merge_limit = 20
    cfg.discovery.ttl_hours = 999

    try:
        wl = daemon_mod.effective_watchlist(cfg, j)
        tickers = sorted(s.ticker for s in wl)
        assert "AAPL" in tickers and "ZZTEST" in tickers
    finally:
        j.close()
