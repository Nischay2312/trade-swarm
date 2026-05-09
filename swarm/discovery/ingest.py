"""Harvest ticker mentions from Finnhub general headlines plus optional Reddit + RSS.

Candidates are stored via :meth:`Journal.bump_discovery_candidates` and merged with the
configured watchlist in the daemon."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Optional
from urllib.parse import urlparse
from xml.etree import ElementTree

import httpx

from swarm.config import Config

_BLOCKED: frozenset[str] = frozenset(
    """
    THE AND FOR WAS ARE YOU NOT BUT WHAT ALL CAN HER HAS HIS HOW ITS MAY NEW NOR NOW OIL OUR
    OUT OWN SHE TOO TRY TWO WHO WHY YES YET IPO CEO CFO FDA GDP CNN BBC NBA MLB NFL ETF
    SPY ATH YTD OTC SEC IRS ROI NAV EPS CPI PPI LET THAT THIS WITH THEY HAVE BEEN FROM THEM
    THEN SOME MOST HERE WHEN YOUR MORE WILL JUST LIKE DONT MAKE NEED BACK OVER INTO THAN
    EVEN ONLY SUCH SAME ALSO FIND EACH BOTH VERY LOL IMO NFA FYI HIGH LOW OPEN BEEN WERE BEEN
    """.split()
)

_RE_DD = re.compile(r"\$(?P<t>[A-Z]{2,5})\b")
_RE_CAPS = re.compile(r"\b(?P<t>[A-Z]{3,5})\b")


def clean_ticker(raw: str) -> Optional[str]:
    """Best-effort US-style symbol normalization from social text."""
    if not raw:
        return None
    t = str(raw).strip().upper().lstrip("$")
    if len(t) < 2:
        return None

    root = t.split(".", 1)[0]
    if root in _BLOCKED:
        return None

    if "." in t:
        pref, suf = t.split(".", 1)
        if len(pref) > 5 or len(suf) != 1 or not pref.isalpha() or not suf.isalpha():
            return None
        return f"{pref}.{suf}"

    if not t.isalpha() or len(t) > 5:
        return None
    if t in _BLOCKED:
        return None
    return t


def pairs_from_news_items(items: Iterable) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for n in items:
        for tic in getattr(n, "tickers", ()) or ():
            c = clean_ticker(tic)
            if c:
                pairs.append((c, "finnhub_related"))
    return pairs


def collect_finnhub_general(cfg: Config) -> list[tuple[str, str]]:
    if not cfg.discovery.finnhub_general:
        return []
    if cfg.providers.news not in {"finnhub", "finnhub_agg"}:
        return []

    from swarm.providers.finnhub_news import FinnhubNewsProvider

    fh = FinnhubNewsProvider(api_key_env=cfg.providers.finnhub_api_key_env)
    try:
        return pairs_from_news_items(fh.search("general", limit=120))
    finally:
        fh.close()


def collect_reddit(client: httpx.Client, cfg: Config) -> list[tuple[str, str]]:
    if not cfg.discovery.reddit_enabled:
        return []

    ua = (
        "trading-swarm/1.0 (personal bot ticker discovery;"
        "+https://alpaca.markets)"
    )

    pairs: list[tuple[str, str]] = []
    lim = max(8, min(cfg.discovery.reddit_posts, 40))

    for raw in cfg.discovery.reddit_subreddits[:8]:
        raw_st = raw.strip()
        low = raw_st.lower()
        if "reddit.com" in low:
            path_parts = [
                p for p in urlparse(raw_st).path.strip("/").split("/") if p
            ]
            sub = ""
            if len(path_parts) >= 2 and path_parts[0].lower() == "r":
                sub = path_parts[1]
            elif path_parts:
                sub = path_parts[-1]
        else:
            sub = raw_st.lstrip("r/")

        sub = "".join(c for c in sub if c.isascii() and (c.isalnum() or c == "_"))
        if not sub:
            continue
        sub = sub.lower()

        try:
            r = client.get(
                f"https://www.reddit.com/r/{sub}/hot.json",
                params={"limit": lim},
                headers={"User-Agent": ua},
                timeout=22.0,
            )
            if r.status_code != 200:
                continue
            data = r.json()
        except Exception:
            continue

        text_parts: list[str] = []
        for child in (data.get("data") or {}).get("children", [])[:lim]:
            pd = child.get("data") or {}
            text_parts.append(str(pd.get("title", "")))
            text_parts.append(str(pd.get("selftext", "")))
        blob = "\n".join(text_parts).upper()

        for m in _RE_DD.finditer(blob):
            ct = clean_ticker(m.group("t"))
            if ct:
                pairs.append((ct, f"reddit_r/{sub}"))
    return pairs


def _gather_feed_text(xml_txt: str) -> str:
    """Flatten RSS / Atom-ish XML into one uppercase blob."""
    try:
        root = ElementTree.fromstring(xml_txt)
        return "".join(root.itertext())[:240_000].upper()
    except ElementTree.ParseError:
        return xml_txt.upper()


def collect_rss(client: httpx.Client, urls: Iterable[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    for url in urls:
        url = str(url).strip()
        if not url:
            continue
        dom = urlparse(url).hostname or "rss"

        try:
            r = client.get(url, timeout=30.0, follow_redirects=True)
            if r.status_code >= 400:
                continue
            blob = _gather_feed_text(r.text)
        except Exception:
            continue

        dd = {m.group("t") for m in _RE_DD.finditer(blob)}
        extras: list[str] = []
        if not dd:
            for m in _RE_CAPS.finditer(blob):
                ct = clean_ticker(m.group("t"))
                if ct:
                    extras.append(ct)

        for sym in dd:
            ct = clean_ticker(sym)
            if ct:
                out.append((ct, f"rss:{dom}"))
        for ct in extras:
            out.append((ct, f"rss_caps:{dom}"))

    return out


def harvest_discovery_pairs(cfg: Config) -> list[tuple[str, str]]:
    """Return dedup-ish list of ticker/source bumps for one ingest pass."""
    out: list[tuple[str, str]] = []

    out.extend(collect_finnhub_general(cfg))

    if not cfg.discovery.reddit_enabled and not cfg.discovery.rss_feeds:
        return out

    with httpx.Client(timeout=26.0, follow_redirects=True) as cli:
        if cfg.discovery.reddit_enabled:
            out.extend(collect_reddit(cli, cfg))

        rss = [u for u in cfg.discovery.rss_feeds if isinstance(u, str)]
        out.extend(collect_rss(cli, rss[: cfg.discovery.rss_feed_limit]))

    return out
