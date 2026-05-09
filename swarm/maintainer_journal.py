"""Append-only audit trail for maintainer cycles (survives process restarts).

Each line in ``runs.jsonl`` is one JSON object so humans and the next agent run
can see what happened previously.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from swarm.config import Config


def runs_jsonl_path(cfg: Config) -> Path:
    p = cfg.app.data_dir / "maintainer" / "runs.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def append_run(cfg: Config, record: dict[str, Any]) -> Path:
    """Append one JSON line (UTC timestamp added if missing)."""
    path = runs_jsonl_path(cfg)
    row = dict(record)
    row.setdefault("ts", datetime.now(timezone.utc).isoformat())
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def load_recent_runs(cfg: Config, *, limit: int = 20) -> list[dict[str, Any]]:
    path = runs_jsonl_path(cfg)
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-max(1, limit) :]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def recent_runs_bundle_section(cfg: Config, *, limit: int = 15) -> list[str]:
    """Human-readable lines for ``last_bundle.txt``."""
    rows = load_recent_runs(cfg, limit=limit)
    if not rows:
        return ["(no prior maintainer runs logged yet — see data/maintainer/runs.jsonl)"]
    lines: list[str] = []
    for r in rows:
        ts = str(r.get("ts", ""))[:19]
        st = r.get("status", "")
        fid = r.get("findings") or []
        nf = r.get("new_feedback")
        ag = (r.get("agent") or {}) if isinstance(r.get("agent"), dict) else {}
        rep = (r.get("repair") or {}) if isinstance(r.get("repair"), dict) else {}
        summ = str(r.get("summary") or "")[:200]
        lines.append(
            f"- [{ts}] status={st} findings={fid} new_feedback={nf} "
            f"agent={ag.get('status')} repair={rep.get('status')} — {summ}"
        )
    return lines
