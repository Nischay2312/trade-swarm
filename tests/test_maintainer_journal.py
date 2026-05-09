"""Maintainer journal append."""

from __future__ import annotations

import json
from pathlib import Path

from swarm.config import load


def test_runs_jsonl_append(tmp_path: Path) -> None:
    import os

    os.environ["SWARM_CONFIG"] = str(
        Path(__file__).resolve().parents[1] / "config.example.toml"
    )
    cfg = load()
    cfg.app.data_dir = tmp_path

    from swarm.maintainer_journal import append_run, load_recent_runs

    append_run(cfg, {"status": "test", "summary": "x"})
    rows = load_recent_runs(cfg, limit=5)
    assert len(rows) == 1
    assert rows[0]["status"] == "test"
