"""One-shot Finnhub sanity check — prints headline samples, never secrets."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from swarm.config import REPO_ROOT, load as load_cfg
from swarm.providers.registry import build_news


def main() -> None:
    cfg = load_cfg()
    name = cfg.providers.news
    print(f"providers.news={name!r}  FINNHUB key env={cfg.providers.finnhub_api_key_env!r}")
    try:
        np = build_news(cfg)
    except Exception as e:
        print(f"build_news failed: {e}")
        raise SystemExit(2) from e
    if np is None:
        print("News provider disabled (news=none or factory returned None).")
        raise SystemExit(1)

    # First two watchlist names, or fallback
    symbols = cfg.watchlist[:3] if cfg.watchlist else []
    if not symbols:
        from swarm.core import AssetClass, Symbol

        symbols = [Symbol("AAPL", "", AssetClass.EQUITY, "USD")]

    since = datetime.now(timezone.utc) - timedelta(days=3)
    try:
        items = np.feed(symbols, since=since, limit=8)
    finally:
        try:
            np.close()
        except Exception:
            pass

    print(f"feed returned {len(items)} item(s) for {len(symbols)} symbol(s)")
    for i, it in enumerate(items[:5], start=1):
        print(f"  {i}. {it.title[:100]!r}")
    print("repo root:", REPO_ROOT)


if __name__ == "__main__":
    main()
