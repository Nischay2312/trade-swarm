"""Tests for maintainer log health heuristics."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from swarm.config import load
from swarm.maintainer import combined_log_text_for_health_scan, tail_text_file
from swarm.maintainer_health import findings_fingerprint, scan_log_text


@pytest.fixture()
def cfg_tmp_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[object, Path]:
    """Config with isolated data_dir."""
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    os.environ["SWARM_CONFIG"] = str(Path(__file__).resolve().parents[1] / "config.example.toml")
    cfg = load()
    cfg.app.data_dir = tmp_path
    cfg.maintainer.log_glob = "logs/*.log"
    cfg.maintainer.log_tail_lines = 500
    cfg.maintainer.health_scan_enabled = True
    return cfg, tmp_path


def test_health_scan_aggregate_includes_secondary_log_when_newest_is_clean(
    cfg_tmp_data: tuple[object, Path],
) -> None:
    """Broker lines in a quieter run log must not disappear behind a heartbeat file."""
    cfg, root = cfg_tmp_data
    logs_dir = root / "logs"
    logs_dir.mkdir()
    stale = logs_dir / "serve_run1.log"
    fresh = logs_dir / "serve.log"
    stale.write_text(
        "2026 httpx INFO POST paper-api...\nHTTP/1.1 403 Forbidden\n"
        "pattern day trading protection\n",
        encoding="utf-8",
    )
    fresh.write_text("\n".join([f"{i} INFO heartbeat" for i in range(200)]), encoding="utf-8")
    now = time.time()
    os.utime(stale, (now - 1000, now - 1000))
    os.utime(fresh, (now, now))

    blob = combined_log_text_for_health_scan(cfg)
    found = scan_log_text(blob)
    ids = {f.id for f in found}
    assert "http_403" in ids
    assert "pattern_day_trading" in ids

    from swarm.maintainer import newest_matching_log

    primary = newest_matching_log(cfg)
    assert primary is not None and primary.name == fresh.name
    clean_only = tail_text_file(primary, cfg.maintainer.log_tail_lines)
    assert not any(f.id == "http_403" for f in scan_log_text(clean_only))


def test_scan_finds_403_and_pdt() -> None:
    log = "2026-01-01 HTTP/1.1 403 Forbidden\npattern day trading protection\n"
    found = scan_log_text(log)
    ids = {f.id for f in found}
    assert "http_403" in ids
    assert "pattern_day_trading" in ids


def test_scan_skips_finnhub_company_news_403() -> None:
    log = (
        'INFO httpx HTTP Request: GET '
        'https://finnhub.io/api/v1/company-news?symbol=SHOP.TO&from=2026-05-05 '
        '"HTTP/1.1 403 Forbidden"\n'
    )
    found = scan_log_text(log)
    assert not any(f.id == "http_403" for f in found)


def test_scan_skips_finnhub_company_news_403_when_url_wraps() -> None:
    """httpx logging can break the host across lines; still treat as Finnhub noise."""
    log = (
        "2026-05-07 17:01:54,596 INFO    httpx — HTTP Request: GET https://fi\n\n"
        "nnhub.io/api/v1/company-news?symbol=SHOP.TO&from=2026-05-05&to=2026-05\n"
        '-07 "HTTP/1.1 403 Forbidden"\n'
    )
    found = scan_log_text(log)
    assert not any(f.id == "http_403" for f in found)


def test_scan_skips_finnhub_company_news_403_when_nuls_split_host() -> None:
    """NUL bytes in tails can break naive ``finnhub.io`` substring matching."""
    log = (
        "INFO httpx GET https://fi\x00nnhub.io/api/v1/company-news?symbol=RY.TO&from=x&to=y "
        '"HTTP/1.1 403 Forbidden"\n'
    )
    found = scan_log_text(log)
    assert not any(f.id == "http_403" for f in found)


def test_scan_traceback() -> None:
    log = "INFO x\nTraceback (most recent call last):\n  File \"a.py\"\nValueError: x\n"
    found = scan_log_text(log)
    assert any(f.id == "python_traceback" for f in found)


def test_fingerprint_stable() -> None:
    log = "HTTP 403\n"
    a = scan_log_text(log)
    assert findings_fingerprint(a) == findings_fingerprint(a)


def test_tail_text_file_strips_nul_bytes(tmp_path: Path) -> None:
    p = tmp_path / "x.log"
    p.write_bytes(b"hello\x00world\nline2\n")
    out = tail_text_file(p, 10)
    assert "\x00" not in out
    assert "helloworld" in out
