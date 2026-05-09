from __future__ import annotations

from swarm.agents.orchestrator import stop_take_exit_reason
from swarm.curator import keyword_hits, scan_journal_news_rows


def test_stop_take_buy_stopped_out() -> None:
    row = {"side": "buy", "stop_price": 100.0, "take_profit_price": 120.0}
    assert stop_take_exit_reason(row, 99.9) == "stop"
    assert stop_take_exit_reason(row, 100.0) == "stop"
    assert stop_take_exit_reason(row, 119.9) is None
    assert stop_take_exit_reason(row, 120.0) == "take_profit"


def test_stop_take_sell_short() -> None:
    row = {"side": "sell", "stop_price": 105.0, "take_profit_price": 90.0}
    assert stop_take_exit_reason(row, 105.5) == "stop"
    assert stop_take_exit_reason(row, 89.5) == "take_profit"


def test_curator_keyword_hits() -> None:
    ws = keyword_hits(
        keywords=["sec", "chapter 11"],
        recent_news_dicts=[
            {"title": "SEC probes vendor", "summary": "Compliance note"},
            {"title": "Earnings beat", "summary": "Nothing here"},
        ],
    )
    assert any("SEC" in w or "sec" in w for w in ws)


def test_curator_journal_scan_helpers() -> None:
    hits = scan_journal_news_rows(
        [{"title": "Bankruptcy filing", "summary": ""}],
        ["bankruptcy"],
    )
    assert hits
