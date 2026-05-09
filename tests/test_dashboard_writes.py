from __future__ import annotations

from pathlib import Path

from swarm.config import Config
from swarm.reporting.dashboard import write_performance_html
from swarm.storage import Journal


def test_dashboard_html_writes(tmp_path: Path) -> None:
    db = tmp_path / "swarm.db"
    journal = Journal(db)
    journal.close()

    cfg = Config()
    cfg.app.data_dir = tmp_path

    out = tmp_path / "dash.html"
    journal2 = Journal(db)
    try:
        write_performance_html(cfg=cfg, journal=journal2, path=out)
    finally:
        journal2.close()

    text = out.read_text(encoding="utf-8")
    assert "trading-swarm performance" in text
    assert "<table>" in text
