"""Keyword curator — cheap guard-rail on headlines before Risk runs.

Configurable via ``[curator]`` in ``config.toml``. Hits are surfaced in agent
context as ``curator_warnings`` and the Risk **stub** hard-blocks when the list
is non-empty. Live LLM Risk sees the same strings in its prompt/context.
"""

from __future__ import annotations

from typing import Any, Iterable


def keyword_hits(
    *,
    keywords: list[str],
    recent_news_dicts: Iterable[dict[str, Any]],
) -> list[str]:
    """Return human-readable warning lines for substring matches."""
    keys = [k.strip() for k in keywords if k and k.strip()]
    if not keys:
        return []
    out: list[str] = []
    for item in recent_news_dicts:
        blob = f"{item.get('title', '')} {item.get('summary', '')}".lower()
        if not blob.strip():
            continue
        title = str(item.get("title", ""))[:200]
        for kw in keys:
            if kw.lower() in blob:
                out.append(f"keyword match {kw!r} → {title!r}")
    return out[:40]


def scan_journal_news_rows(
    rows: Iterable[dict[str, Any]],
    keywords: list[str],
) -> list[str]:
    """Scan raw SQL rows with ``title`` / ``summary`` columns (daemon job)."""
    hits: list[str] = []
    for r in rows:
        hits.extend(
            keyword_hits(
                keywords=keywords,
                recent_news_dicts=[
                    {"title": r.get("title", ""), "summary": r.get("summary", "")}
                ],
            )
        )
    return hits
