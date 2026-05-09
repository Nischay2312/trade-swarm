"""Maintainer: health scan, feedback bundle, optional cursor-agent + shell hook, Discord summary.

Dangerous when ``invoke_cursor_cli`` or ``repair_command`` mutates the repo or system.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from swarm.config import REPO_ROOT, Config
from swarm.maintainer_journal import recent_runs_bundle_section

log = logging.getLogger("swarm.maintainer")

# Broker/API errors often land in rotated run logs; a frequently-touched heartbeat
# file can otherwise be the single "newest" match and hide 403 / PDT lines.
_MAINTAINER_HEALTH_LOG_FILES = 8

_AGENT_INSTRUCTIONS = """\
You are the **trading-swarm maintainer** (autonomous dev agent). Repository root: {repo_root}

**Inputs:** Open and read the bundle file end-to-end. It contains:
- `## maintainer_history` — compact audit lines from prior cycles (`data/maintainer/runs.jsonl`).
- `## health_scan` — regex/heuristic hits on recent daemon logs (combined tails of several newest matching files — 403, PDT, tracebacks, bridge errors, etc.).
- `## recent_feedback` — JSON lines from the human operator (Discord `/feedback`). Treat these as priority instructions.
- `## log_tail` — raw daemon/serve logs.

**Your responsibilities:**
1. **Health / errors:** If logs show fixable code or config issues (e.g. unhandled broker errors, wrong assumptions, missing guards), patch the repo. Prefer small, testable diffs.
2. **Feedback:** Implement or fix what the operator asked. If unclear, state assumptions in your report.
3. **Risk:** For changes that materially alter live or paper trading behavior (risk limits, order submission, new dependencies), summarize clearly and recommend the human confirm — you may still fix obvious bugs (logging, typing, safe guards).
4. **Approval / ping:** If you cannot safely fix something, or you need a secret/config change outside the repo, say so explicitly in the report for Discord.

**Operator reality (read this — avoids "it didn't do what I asked"):**

- **`/feedback` is not a free-form "make the bot say X" channel.** It appends text to `data/feedback/inbox.jsonl`. Automated **public Discord replies** only happen for **explicit phrase hooks** already implemented in `swarm/discord_bot.py` (regex helpers). Open-ended "send message Y in Discord" needs a **new slash command**, a **new hook**, or **clear implementable code** — not magic.
- **Refusals:** Do **not** implement automation that posts **targeted insults / harassment** at a **named person**. Say so in `follow_ups` and in plain language in the report body.
- **Process restarts:** Edits to `swarm/discord_bot.py` (slash commands, `/feedback` behavior) load in the **Discord bot process** (`python -m swarm discord` child under `swarm serve`). The human must **restart `swarm serve`** (or that child) to pick them up. The restart flag file is mainly for supervisors that restart **`serve`** — mention **discord** in `follow_ups` when only the bot changed.
- **"Ping me when it's done":** You cannot @mention the user from this CLI run. The maintainer may post a **short summary** to the configured notify channel **after** you exit; put actionable follow-ups in **MAINTAINER_REPORT** `follow_ups`. Full agent stdout/stderr is written to ``data/maintainer/last_agent_stdout.txt`` and ``last_agent_stderr.txt`` when non-empty; the maintainer Discord ping **attaches** those as ``.txt`` downloads (``maintainer_agent_stdout.txt`` / ``maintainer_agent_stderr.txt``) rather than pasting huge transcripts in chat.
- **Benign visible ping without `/feedback` tricks:** The operator can set ``DISCORD_ON_READY_MESSAGE`` in ``.env`` (see ``[alerts].discord_on_ready_message_env``). On the next Discord bot start, the bot posts that text once to the notify channel (optional mention via ``DISCORD_MENTION_USER_ID``). Good for "deploy verified" or custom safe boilerplate — **not** for routing insults at people.
- **Workspace:** Apply edits only under this repo root (`{repo_root}`). If your tools cannot write here, say so in the report — nothing will "apply" on the operator's machine.

**Output:** End your response with:

MAINTAINER_REPORT
summary: <one line>
files_touched: <comma-separated or "none">
human_approval_recommended: yes|no
follow_ups: <bullets or "none">
MAINTAINER_REPORT_END

Now read the bundle file at: {bundle_path}

**Restart & process control:** If you change Python modules or ``config.toml`` that **``swarm serve``** (or its **daemon** child) loads, write **one line** (reason) to ``{restart_flag_path}`` so **``swarm supervisor``** can restart ``serve``. Discord-only edits still need **serve** (or the discord child) restarted — say so in ``follow_ups``. Do **not** kill arbitrary OS processes from this run; the Cursor CLI does not own your Windows services. Other safe options for the human: ``[maintainer].repair_command`` (trusted local script they configured), or CLI **``swarm maintainer-request-restart``**.
"""


def feedback_inbox_path(cfg: Config) -> Path:
    p = cfg.app.data_dir / "feedback" / "inbox.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def maintainer_dir(cfg: Config) -> Path:
    d = cfg.app.data_dir / "maintainer"
    d.mkdir(parents=True, exist_ok=True)
    return d


def restart_flag_path(cfg: Config) -> Path:
    """Supervisor watches this file; write one line (reason) to request ``serve`` restart."""
    return maintainer_dir(cfg) / "restart_serve_requested.txt"


def request_serve_restart(cfg: Config, reason: str = "") -> Path:
    """Create/update restart flag (supervisor consumes on restart)."""
    p = restart_flag_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text((reason or "restart requested").strip()[:800] + "\n", encoding="utf-8")
    log.info("maintainer: restart requested → %s", p)
    return p


def take_restart_reason_if_restarting(cfg: Config, *, will_restart: bool) -> str | None:
    """If restarting, read and delete the flag file; otherwise leave it."""
    p = restart_flag_path(cfg)
    if not will_restart or not p.is_file():
        return None
    try:
        return p.read_text(encoding="utf-8").strip() or None
    finally:
        try:
            p.unlink()
        except OSError:
            pass


def _state_path(cfg: Config) -> Path:
    return maintainer_dir(cfg) / "state.json"


def load_maintainer_state(cfg: Config) -> dict[str, Any]:
    p = _state_path(cfg)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_maintainer_state(cfg: Config, data: dict[str, Any]) -> None:
    p = _state_path(cfg)
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")


def feedback_line_count(cfg: Config) -> int:
    path = feedback_inbox_path(cfg)
    if not path.is_file():
        return 0
    try:
        return sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())
    except OSError:
        return 0


def append_feedback(
    cfg: Config,
    *,
    user_id: int,
    username: str,
    message: str,
    source: str = "discord",
) -> Path:
    """Append one JSON line to the feedback inbox (newline-delimited)."""
    path = feedback_inbox_path(cfg)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "user_id": user_id,
        "username": username,
        "message": message.strip(),
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def tail_text_file(path: Path, max_lines: int) -> str:
    if not path.is_file():
        return f"(missing: {path})"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        return f"(read error: {path}: {e})"
    if len(lines) <= max_lines:
        text = "\n".join(lines)
    else:
        text = "\n".join(lines[-max_lines:])
    # Log files can contain NULs; keep tails safe for UTF-8 bundles and editor tools.
    return text.replace("\x00", "")


def matching_logs_by_recency(cfg: Config, *, limit: int) -> list[Path]:
    pattern = str((cfg.app.data_dir / cfg.maintainer.log_glob).resolve())
    matches = sorted(
        glob.glob(pattern), key=lambda p: Path(p).stat().st_mtime, reverse=True
    )
    return [Path(p) for p in matches[:limit]]


def newest_matching_log(cfg: Config) -> Path | None:
    logs = matching_logs_by_recency(cfg, limit=1)
    return logs[0] if logs else None


def combined_log_text_for_health_scan(cfg: Config) -> str:
    """Tails from several newest log files (each up to ``log_tail_lines``)."""
    logs = matching_logs_by_recency(cfg, limit=_MAINTAINER_HEALTH_LOG_FILES)
    if not logs:
        return ""
    cap = max(1, int(cfg.maintainer.log_tail_lines))
    parts: list[str] = []
    for p in logs:
        chunk = tail_text_file(p, cap)
        parts.append(f"--- maintainer-health: {p.name}\n{chunk}")
    return "\n".join(parts)


def recent_feedback_lines(cfg: Config) -> list[dict[str, Any]]:
    path = feedback_inbox_path(cfg)
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[dict[str, Any]] = []
    for line in lines[-max(1, cfg.maintainer.feedback_tail_entries) :]:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def build_maintainer_bundle(
    cfg: Config,
    *,
    findings_lines: list[str],
    log_path: Path | None,
    log_tail: str,
) -> tuple[Path, str]:
    """Write ``data/maintainer/last_bundle.txt`` and return (path, contents)."""
    parts: list[str] = []
    parts.append("# trading-swarm maintainer bundle")
    parts.append(f"generated_utc={datetime.now(timezone.utc).isoformat()}")
    parts.append(f"data_dir={cfg.app.data_dir}")
    parts.append(f"repo_root={REPO_ROOT}")
    parts.append("")
    parts.append("## maintainer_history (recent runs — audit trail)")
    parts.extend(recent_runs_bundle_section(cfg, limit=15))
    parts.append("")
    parts.append("## health_scan (heuristic — verify in log_tail)")
    if findings_lines:
        parts.extend(findings_lines)
    else:
        parts.append("(no known signatures matched in this log slice)")
    parts.append("")
    parts.append("## recent_feedback (json objects, oldest→newest in slice)")
    for row in recent_feedback_lines(cfg):
        parts.append(json.dumps(row, ensure_ascii=False))
    parts.append("")
    parts.append("## log_tail")
    if log_path is None:
        parts.append(f"(no files matched glob {cfg.maintainer.log_glob} under {cfg.app.data_dir})")
    else:
        parts.append(f"file={log_path}")
        parts.append(log_tail)
    body = "\n".join(parts) + "\n"
    # Log tails can contain NULs (e.g. mixed-encoding binaries); strip so the
    # bundle stays plain UTF-8 text for agents and editors.
    body = body.replace("\x00", "")
    out = maintainer_dir(cfg) / "last_bundle.txt"
    out.write_text(body, encoding="utf-8")
    (maintainer_dir(cfg) / "last_agent_prompt.txt").write_text(
        _AGENT_INSTRUCTIONS.format(
            repo_root=str(REPO_ROOT),
            bundle_path=str(out),
            restart_flag_path=str(restart_flag_path(cfg)),
        ),
        encoding="utf-8",
    )
    return out, body


def refresh_maintainer_bundle(cfg: Config) -> tuple[Path, str]:
    """Used by CLI: same scan + bundle as ``run_maintainer_cycle`` without agent/repair."""
    from swarm.maintainer_health import scan_log_text

    log_path = newest_matching_log(cfg)
    log_tail = (
        tail_text_file(log_path, cfg.maintainer.log_tail_lines) if log_path else ""
    )
    health_blob = combined_log_text_for_health_scan(cfg)
    findings: list[Any] = []
    if cfg.maintainer.health_scan_enabled and health_blob.strip():
        findings = scan_log_text(health_blob)
    lines = _format_findings_lines(findings)
    return build_maintainer_bundle(
        cfg, findings_lines=lines, log_path=log_path, log_tail=log_tail
    )


def _agent_cli_argv(cfg: Config) -> list[str]:
    """Split ``agent_cli_binary`` / ``cli_binary`` and ensure headless flags.

    Modern Cursor CLI (**agent**) requires ``--print`` (non-interactive) and
    ``--trust`` (no workspace prompt). It takes the **prompt as argv**, not stdin.
    """
    raw = (cfg.maintainer.agent_cli_binary or cfg.agents.cli_binary or "agent").strip()
    parts = shlex.split(raw)
    if not parts:
        parts = ["agent"]
    exe = parts[0]
    rest = parts[1:]
    out = [exe]
    if "--print" not in rest:
        out.append("--print")
    if "--trust" not in rest:
        out.append("--trust")
    out.extend(rest)
    return out


_AGENT_IO_CAP = 500_000


def _write_maintainer_agent_io_files(cfg: Config, stdout: str, stderr: str) -> None:
    """Persist full agent stdout/stderr for humans (Discord previews stay short)."""
    d = maintainer_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)

    def cap_text(s: str) -> str:
        if len(s) <= _AGENT_IO_CAP:
            return s
        return f"... [truncated, total {len(s)} chars]\n" + s[-_AGENT_IO_CAP:]

    (d / "last_agent_stdout.txt").write_text(cap_text(stdout or ""), encoding="utf-8")
    err = stderr or ""
    if err.strip():
        (d / "last_agent_stderr.txt").write_text(cap_text(err), encoding="utf-8")
    else:
        err_path = d / "last_agent_stderr.txt"
        if err_path.is_file():
            try:
                err_path.unlink()
            except OSError:
                pass


def run_maintainer_cursor_agent(cfg: Config, bundle_path: Path) -> dict[str, Any]:
    """Invoke Cursor ``agent`` CLI in headless mode (``--print --trust``).

    Full instructions are written to ``data/maintainer/last_agent_prompt.txt`` by
    ``build_maintainer_bundle``; we pass a short positional prompt so Windows
    command-line limits are not exceeded.
    """
    if not os.environ.get("CURSOR_API_KEY", "").strip():
        log.warning("maintainer: invoke_cursor_cli set but CURSOR_API_KEY missing — skip agent")
        return {
            "status": "skipped",
            "reason": "CURSOR_API_KEY not set",
        }

    instr_file = maintainer_dir(cfg) / "last_agent_prompt.txt"
    prompt = (
        "You are the trading-swarm maintainer. Read the UTF-8 file below completely, "
        "then follow it (including MAINTAINER_REPORT). "
        "That file references the bundle path and restart-flag path.\n"
        f"Instructions file: {instr_file}\n"
        f"Bundle markdown: {bundle_path}\n"
        f"Workspace / repo root: {REPO_ROOT}"
    )
    argv = (
        _agent_cli_argv(cfg)
        + ["--workspace", str(REPO_ROOT), prompt]
    )
    # Avoid absurd timeouts from config typos (e.g. 90000s misread as hours).
    raw_to = int(cfg.maintainer.agent_timeout_sec)
    timeout = max(60, min(raw_to, 6 * 3600))
    if raw_to != timeout:
        log.warning("maintainer: agent_timeout_sec clamped %s → %s", raw_to, timeout)
    log.warning(
        "maintainer: invoking agent (headless) argv0=%s timeout=%ss",
        argv[0] if argv else "?",
        timeout,
    )
    # Windows defaults to cp1252 for pipe decoding; agent/Node often emit UTF-8.
    _agent_env = os.environ.copy()
    _agent_env.setdefault("PYTHONUTF8", "1")
    _agent_env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(REPO_ROOT),
            env=_agent_env,
        )
    except FileNotFoundError as e:
        log.error("maintainer: agent binary not found: %s", e)
        return {"status": "error", "error": str(e)}
    except subprocess.TimeoutExpired:
        log.error("maintainer: agent timed out after %ss", timeout)
        return {"status": "timeout"}

    raw_out = proc.stdout or ""
    raw_err = proc.stderr or ""
    _write_maintainer_agent_io_files(cfg, raw_out, raw_err)
    out_tail = raw_out[-12_000:]
    err_tail = raw_err[-6000:]
    ok = proc.returncode == 0
    log.info(
        "maintainer: agent exit=%s stdout_chars=%s stderr_chars=%s",
        proc.returncode,
        len(proc.stdout or ""),
        len(proc.stderr or ""),
    )
    if not ok and err_tail.strip():
        log.warning("maintainer: agent stderr (tail): %s", err_tail[-1200:])
    return {
        "status": "ok" if ok else "failed",
        "returncode": proc.returncode,
        "stdout_tail": out_tail,
        "stderr_tail": err_tail,
    }


def _health_json(findings: list[Any]) -> str:
    try:
        return json.dumps([getattr(f, "id", str(f)) for f in findings], ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return "[]"


def _format_findings_lines(findings: list[Any]) -> list[str]:
    lines: list[str] = []
    for f in findings:
        lines.append(
            f"- [{f.severity}] {f.id} (x{f.match_count}): {f.hint}"
        )
        if f.sample:
            samp = f.sample[:400]
            lines.append(f"  sample: {samp}")
    return lines


def _notify_cooldown_blocks(
    cfg: Config,
    *,
    state: dict[str, Any],
    health_fp: str,
    new_feedback: bool,
) -> bool:
    """If True, skip Discord for duplicate health-only signal."""
    when = (cfg.maintainer.notify_when or "issues_or_feedback").lower()
    if when != "issues_or_feedback":
        return False
    if new_feedback or health_fp == "clean":
        return False
    last_fp = str(state.get("last_notified_health_fp") or "")
    last_ts_s = str(state.get("last_notify_iso") or "")
    if health_fp != last_fp:
        return False
    try:
        last_ts = datetime.fromisoformat(last_ts_s.replace("Z", "+00:00"))
        if last_ts.tzinfo is None:
            last_ts = last_ts.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    cool = max(0, int(cfg.maintainer.notify_cooldown_minutes))
    return datetime.now(timezone.utc) - last_ts < timedelta(minutes=cool)


def _should_notify_discord(
    cfg: Config,
    *,
    findings: list[Any],
    new_feedback: bool,
    agent_summary: dict[str, Any] | None,
    repair_summary: dict[str, Any] | None,
    cooldown_skip: bool,
) -> bool:
    if not cfg.maintainer.notify_discord:
        return False
    when = (cfg.maintainer.notify_when or "never").lower()
    if when == "never":
        return False
    if cooldown_skip:
        log.info("maintainer: Discord notify skipped (health cooldown, no new feedback)")
        return False

    ag_st = (agent_summary or {}).get("status")
    agent_err = ag_st in ("failed", "error", "timeout")
    rep = repair_summary or {}
    repair_err = rep.get("status") in ("timeout", "error") or (
        rep.get("status") == "ran" and rep.get("returncode") not in (None, 0)
    )

    if when == "always":
        return True
    if when == "errors_only":
        return bool(agent_err or repair_err)
    return bool(findings or new_feedback or agent_err or repair_err)


def _discord_message(
    *,
    findings: list[Any],
    new_feedback: bool,
    agent_summary: dict[str, Any] | None,
    repair_summary: dict[str, Any] | None,
    bundle_path: Path,
    attach_agent_transcripts: bool = False,
) -> str:
    lines = [
        "**trading-swarm maintainer**",
        f"time `{datetime.now(timezone.utc).isoformat()}`",
        f"bundle `{bundle_path.name}`",
    ]
    if findings:
        ids = ", ".join(f"{f.id}({f.severity})" for f in findings)
        lines.append(f"health: **{len(findings)}** finding(s) — {ids}")
    else:
        lines.append("health: no signature matches in log slice")
    lines.append(
        "feedback: **new** inbox lines" if new_feedback else "feedback: (no new lines)"
    )
    if agent_summary:
        lines.append(
            f"agent: `{agent_summary.get('status')}` rc={agent_summary.get('returncode', '—')}"
        )
        ag_st = str(agent_summary.get("status") or "")
        if ag_st not in ("skipped",):
            if attach_agent_transcripts:
                lines.append(
                    "Maintainer Cursor output: **attached** as "
                    "`maintainer_agent_stdout.txt` (and `maintainer_agent_stderr.txt` if present)."
                )
            else:
                try:
                    log_rel = str(
                        (bundle_path.parent / "last_agent_stdout.txt")
                        .resolve()
                        .relative_to(REPO_ROOT.resolve())
                    )
                except ValueError:
                    log_rel = str(bundle_path.parent / "last_agent_stdout.txt")
                lines.append(f"agent full stdout: `{log_rel}`")
        if not attach_agent_transcripts:
            tail = str(agent_summary.get("stdout_tail") or "")[-5000:]
            if tail.strip():
                lines.append("agent stdout (preview):\n```text\n" + tail + "\n```")
            if str(agent_summary.get("status")) == "failed":
                et = str(agent_summary.get("stderr_tail") or "")[-4000:]
                if et.strip():
                    lines.append("agent stderr (preview):\n```text\n" + et + "\n```")
    if repair_summary and str(repair_summary.get("status")) != "skipped":
        lines.append(
            f"repair: `{repair_summary.get('status')}` "
            f"rc={repair_summary.get('returncode', '—')}"
        )
    return "\n".join(lines)


def maybe_notify_discord(
    cfg: Config, *, text: str, transcript_paths: list[Path] | None = None
) -> None:
    from swarm.alerts.discord_bot_notify import (
        notify_via_discord_bot_long,
        notify_via_discord_bot_maintainer,
    )

    mention = cfg.maintainer.notify_mention
    try:
        if transcript_paths:
            notify_via_discord_bot_maintainer(cfg, text, transcript_paths, mention=mention)
        else:
            notify_via_discord_bot_long(cfg, text, mention=mention)
    except Exception as e:  # noqa: BLE001
        log.warning("maintainer: Discord notify failed: %s", e)


def run_maintainer_cycle(cfg: Config) -> dict[str, Any]:
    """Health scan → bundle → optional cursor-agent → optional repair_command → Discord."""
    from swarm.maintainer_health import findings_fingerprint, scan_log_text

    state = load_maintainer_state(cfg)
    prev_fc = int(state.get("last_feedback_line_count") or 0)
    fc = feedback_line_count(cfg)
    new_feedback = fc > prev_fc

    log_path = newest_matching_log(cfg)
    log_tail = (
        tail_text_file(log_path, cfg.maintainer.log_tail_lines) if log_path else ""
    )
    health_blob = combined_log_text_for_health_scan(cfg)

    findings: list[Any] = []
    if cfg.maintainer.health_scan_enabled and health_blob.strip():
        findings = scan_log_text(health_blob)
    health_fp = findings_fingerprint(findings)
    finding_lines = _format_findings_lines(findings)

    bundle_path, _body = build_maintainer_bundle(
        cfg,
        findings_lines=finding_lines,
        log_path=log_path,
        log_tail=log_tail,
    )

    out: dict[str, Any] = {
        "bundle_path": str(bundle_path),
        "health_fp": health_fp,
        "findings": [f.id for f in findings],
        "new_feedback": new_feedback,
    }

    agent_result: dict[str, Any] | None = None
    if cfg.maintainer.invoke_cursor_cli:
        agent_result = run_maintainer_cursor_agent(cfg, bundle_path)
        out["agent"] = agent_result

    repair_result: dict[str, Any] | None = None
    tmpl = (cfg.maintainer.repair_command or "").strip()
    if tmpl:
        hjson = _health_json(findings)
        cmd = (
            tmpl.replace("{bundle_path}", str(bundle_path))
            .replace("{data_dir}", str(cfg.app.data_dir))
            .replace("{repo_root}", str(REPO_ROOT))
            .replace("{health_json}", hjson)
        )
        log.warning("maintainer: running repair_command shell=%s", cfg.maintainer.repair_use_shell)
        try:
            proc = subprocess.run(
                cmd,
                shell=bool(cfg.maintainer.repair_use_shell),
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(30, int(cfg.maintainer.repair_timeout_sec)),
            )
            repair_result = {
                "status": "ran",
                "returncode": proc.returncode,
                "stdout_tail": (proc.stdout or "")[-2500:],
                "stderr_tail": (proc.stderr or "")[-2500:],
            }
        except subprocess.TimeoutExpired:
            repair_result = {"status": "timeout"}
        except Exception as e:  # noqa: BLE001
            repair_result = {"status": "error", "error": str(e)}
        out["repair"] = repair_result
    else:
        out["repair"] = {"status": "skipped"}

    if not cfg.maintainer.invoke_cursor_cli and not tmpl:
        out["status"] = "bundle_only"
        log.info("maintainer: bundle_only → %s", bundle_path)
    else:
        out["status"] = "ran"

    cool_block = _notify_cooldown_blocks(
        cfg, state=state, health_fp=health_fp, new_feedback=new_feedback
    )
    if _should_notify_discord(
        cfg,
        findings=findings,
        new_feedback=new_feedback,
        agent_summary=agent_result,
        repair_summary=repair_result,
        cooldown_skip=cool_block,
    ):
        transcript_paths: list[Path] = []
        if isinstance(agent_result, dict) and str(agent_result.get("status") or "") not in (
            "skipped",
            "",
        ):
            md = maintainer_dir(cfg)
            out_txt = md / "last_agent_stdout.txt"
            if out_txt.is_file() and out_txt.stat().st_size > 0:
                transcript_paths.append(out_txt)
            err_txt = md / "last_agent_stderr.txt"
            if err_txt.is_file() and err_txt.stat().st_size > 0:
                transcript_paths.append(err_txt)

        msg = _discord_message(
            findings=findings,
            new_feedback=new_feedback,
            agent_summary=agent_result,
            repair_summary=repair_result,
            bundle_path=bundle_path,
            attach_agent_transcripts=bool(transcript_paths),
        )
        maybe_notify_discord(cfg, text=msg, transcript_paths=transcript_paths or None)
        state["last_notify_iso"] = datetime.now(timezone.utc).isoformat()
        state["last_notified_health_fp"] = health_fp

    state["last_feedback_line_count"] = fc
    state["last_run_iso"] = datetime.now(timezone.utc).isoformat()
    save_maintainer_state(cfg, state)

    try:
        summ_parts: list[str] = []
        if out.get("findings"):
            summ_parts.append(f"findings={out['findings']}")
        if new_feedback:
            summ_parts.append("new_feedback")
        ar = out.get("agent")
        if isinstance(ar, dict):
            summ_parts.append(f"agent={ar.get('status')}")
        rr = out.get("repair")
        if isinstance(rr, dict):
            summ_parts.append(f"repair={rr.get('status')}")
        summary_line = "; ".join(summ_parts) if summ_parts else "clean"

        from swarm.maintainer_journal import append_run

        audit_agent = None
        if isinstance(ar, dict):
            audit_agent = {
                "status": ar.get("status"),
                "returncode": ar.get("returncode"),
                "stdout_tail": str(ar.get("stdout_tail") or "")[:10_000],
            }
        audit_repair = None
        if isinstance(rr, dict):
            audit_repair = {
                "status": rr.get("status"),
                "returncode": rr.get("returncode"),
            }
        append_run(
            cfg,
            {
                "status": out["status"],
                "health_fp": health_fp,
                "findings": out["findings"],
                "new_feedback": new_feedback,
                "agent": audit_agent,
                "repair": audit_repair,
                "summary": summary_line,
            },
        )
    except Exception as e:  # noqa: BLE001
        log.warning("maintainer: journal append failed: %s", e)

    return out
