"""Print M3+ journal state: new columns, views, row counts, sample agent_runs."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    db = root / "data" / "swarm.db"
    if not db.exists():
        print(f"no database at {db}")
        return

    conn = sqlite3.connect(db)
    c = conn.cursor()

    print("=== agent_runs: M3 columns ===")
    cols = {r[1] for r in c.execute("PRAGMA table_info(agent_runs)").fetchall()}
    for name in (
        "tokens_in",
        "tokens_out",
        "tokens_estimated",
        "agent_id",
        "run_id",
        "cost_usd",
    ):
        print(f"  {name}: {'yes' if name in cols else 'missing'}")

    print("\n=== cost / activity views ===")
    views = {
        r[0]
        for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"
        ).fetchall()
    }
    for v in (
        "v_agent_activity",
        "v_cost_by_model",
        "v_cost_daily",
        "v_cost_by_role",
    ):
        print(f"  {v}: {'yes' if v in views else 'no'}")

    print("\n=== row counts ===")
    for label, sql in [
        ("news", "SELECT COUNT(*) FROM news"),
        ("reflections", "SELECT COUNT(*) FROM reflections"),
        ("embeddings", "SELECT COUNT(*) FROM embeddings"),
        ("signals", "SELECT COUNT(*) FROM signals"),
        ("agent_runs", "SELECT COUNT(*) FROM agent_runs"),
        ("open_trades", "SELECT COUNT(*) FROM trades WHERE closed_at IS NULL"),
        ("closed_trades", "SELECT COUNT(*) FROM trades WHERE closed_at IS NOT NULL"),
    ]:
        n = c.execute(sql).fetchone()[0]
        print(f"  {label}: {n}")

    print("\n=== latest agent_runs (tokens + cursor ids) ===")
    rows = c.execute(
        "SELECT id, role, backend, model, status, tokens_in, tokens_out, "
        "cost_usd, agent_id, run_id FROM agent_runs ORDER BY id DESC LIMIT 5"
    ).fetchall()
    for r in rows:
        print(f"  {r}")

    conn.close()
    print("\ndone.")


if __name__ == "__main__":
    main()
