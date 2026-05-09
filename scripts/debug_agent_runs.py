from __future__ import annotations

import sqlite3
from pathlib import Path


def main() -> None:
    db = Path(__file__).resolve().parents[1] / "data" / "swarm.db"
    if not db.exists():
        raise SystemExit(f"db not found: {db}")

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row

    print("latest scout runs:")
    rows = conn.execute(
        "select id, ts, backend, status, coalesce(error_msg,'') as error_msg "
        "from agent_runs where role='scout' order by id desc limit 8"
    ).fetchall()
    for r in rows:
        d = dict(r)
        em = d.get("error_msg") or ""
        if len(em) > 800:
            d["error_msg"] = em[:800] + "..."
        print(d)

    print("\nlatest agent_runs (all roles):")
    rows = conn.execute(
        "select id, ts, role, backend, model, status, "
        " tokens_in, tokens_out, cost_usd, agent_id, run_id, "
        " coalesce(error_msg,'') as error_msg "
        "from agent_runs order by id desc limit 16"
    ).fetchall()
    for r in rows:
        d = dict(r)
        em = d.get("error_msg") or ""
        if len(em) > 260:
            d["error_msg"] = em[:260] + "..."
        print(d)

    conn.close()


if __name__ == "__main__":
    main()

