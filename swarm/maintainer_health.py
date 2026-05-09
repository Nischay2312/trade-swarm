"""Heuristic log health scan for the maintainer bundle (not a substitute for metrics)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

# (pattern_id, compiled regex, severity, user_hint)
_PATTERNS: list[tuple[str, re.Pattern[str], str, str]] = [
    (
        "http_403",
        re.compile(r"HTTP/1\.1\s+403|HTTP\s+403|\b403\s+Forbidden\b", re.I),
        "high",
        "Broker or API auth block (PDT, account restriction, etc.). "
        "If unrelated to Alpaca, check which upstream returned 403.",
    ),
    (
        "pattern_day_trading",
        re.compile(
            r"pattern day trading|40310100|day trading protection|pdt\b",
            re.I,
        ),
        "high",
        "PDT / day-trade protection. Prefer cash account or execution_mode=cash / pdt_safe.",
    ),
    (
        "broker_rejected",
        re.compile(
            r"broker rejected|execution: blocking|blocked:.*buying_power|"
            r"close_trade_at_market:.*reject|pm: OPEN broker rejected",
            re.I,
        ),
        "medium",
        "Order or preflight rejected — review logs and Alpaca messages.",
    ),
    (
        "python_traceback",
        re.compile(r"^\s*Traceback \(most recent call last\):", re.M),
        "high",
        "Python exception — inspect traceback and fix the underlying bug.",
    ),
    (
        "log_error",
        re.compile(r"\bERROR\b.*swarm\.|\bCRITICAL\b", re.I),
        "medium",
        "Logged error from swarm — trace component name and stack.",
    ),
    (
        "rate_limit",
        re.compile(r"429|rate ?limit|too many requests", re.I),
        "medium",
        "Rate limit — backoff, reduce tick concurrency, or add retries.",
    ),
    (
        "bridge_failure",
        re.compile(
            r"BridgeError|bridge error|cursor-agent exited|CURSOR_API_KEY",
            re.I,
        ),
        "medium",
        "LLM bridge issue — keys, network, or cursor-agent CLI.",
    ),
    (
        "insufficient_funds",
        re.compile(
            r"insufficient|buying power|non-marginable|good faith",
            re.I,
        ),
        "medium",
        "Funding / settlement — align sizing with cash or margin rules.",
    ),
]


@dataclass(frozen=True)
class HealthFinding:
    id: str
    severity: str
    hint: str
    match_count: int
    sample: str


def scan_log_text(log_text: str, *, max_samples: int = 3) -> list[HealthFinding]:
    """Scan one log blob (typically a tail) for known issue signatures."""
    if not log_text or not log_text.strip():
        return []
    lines = log_text.splitlines()
    out: list[HealthFinding] = []
    for fid, rx, sev, hint in _PATTERNS:
        matches = list(rx.finditer(log_text))
        if fid == "http_403":
            filtered: list[re.Match[str]] = []
            for m in matches:
                lo = max(0, m.start() - 260)
                hi = min(len(log_text), m.end() + 80)
                window_raw = log_text[lo:hi].lower().replace("\x00", "")
                # Log formatters sometimes wrap URLs across lines (`https://fi` + newline + `nnhub.io/...`),
                # so require a whitespace-collapsed substring match for the Finnhub skip.
                window_collapsed = re.sub(r"\s+", "", window_raw)
                # Finnhub company-news 403 on free tier / foreign symbols — not a broker auth issue.
                if (
                    "company-news" in window_collapsed
                    and (
                        "finnhub.io" in window_collapsed
                        or "nnhub.io" in window_collapsed
                    )
                ):
                    continue
                filtered.append(m)
            matches = filtered
        if not matches:
            continue
        samples: list[str] = []
        for m in matches[:max_samples]:
            start = max(0, m.start() - 80)
            end = min(len(log_text), m.end() + 120)
            chunk = log_text[start:end].replace("\n", " ").strip()
            if len(chunk) > 220:
                chunk = chunk[:217] + "..."
            samples.append(chunk)
        sample = " | ".join(samples) if samples else ""
        out.append(
            HealthFinding(
                id=fid,
                severity=sev,
                hint=hint,
                match_count=len(matches),
                sample=sample,
            )
        )
    # Traceback: attach first few traceback lines for context
    for i, f in enumerate(out):
        if f.id != "python_traceback":
            continue
        tb_lines: list[str] = []
        for j, line in enumerate(lines):
            if "Traceback (most recent call last):" in line:
                tb_lines = lines[j : min(len(lines), j + 12)]
                break
        if tb_lines:
            snippet = "\n".join(tb_lines)
            if len(snippet) > 500:
                snippet = snippet[:497] + "..."
            out[i] = HealthFinding(
                id=f.id,
                severity=f.severity,
                hint=f.hint,
                match_count=f.match_count,
                sample=snippet,
            )
    return out


def findings_fingerprint(findings: list[HealthFinding]) -> str:
    """Stable hash for cooldown / dedup notifications."""
    if not findings:
        return "clean"
    parts = ",".join(f"{f.id}:{f.match_count}" for f in sorted(findings, key=lambda x: x.id))
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()[:24]
