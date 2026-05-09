"""Supervisor: run ``swarm serve`` as a child process and periodically run the maintainer.

Disabling **[maintainer].enabled** inside ``serve`` avoids duplicate maintainer jobs.

``swarm serve`` itself spawns **daemon** + **discord** children. Stopping only the parent
``serve`` process often **orphans** those children on Windows — use a **process-tree**
kill (see ``_terminate_process_tree``).

Restart policy after each maintainer cycle:

* ``--restart-after-maintainer`` — always stop/start ``serve``.
* Else — restart only if ``data/maintainer/restart_serve_requested.txt`` exists
  (written by the maintainer agent or ``swarm maintainer-request-restart``).
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time

from swarm.config import REPO_ROOT, Config
from swarm.maintainer import restart_flag_path, run_maintainer_cycle, take_restart_reason_if_restarting

log = logging.getLogger("swarm.supervisor")


def _terminate_process_tree(proc: subprocess.Popen | None, *, timeout: float = 45.0) -> None:
    """Stop ``serve`` and every child it spawned (daemon + discord).

    * **Windows:** ``taskkill /PID … /T /F`` (tree kill).
    * **Unix:** ``start_new_session=True`` on Popen + ``os.killpg`` on the group.
    """
    if proc is None or proc.poll() is not None:
        return
    pid = proc.pid
    log.info("supervisor: stopping process tree rooted at pid=%s", pid)

    if sys.platform == "win32":
        # Without /T, ``daemon`` + ``discord`` survive as orphans (serve is only the parent).
        r = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
        err_l = (r.stderr or "").lower()
        gone = r.returncode != 0 and (
            "not found" in err_l or "cannot find" in err_l
        )
        if r.returncode != 0 and not gone:
            log.warning(
                "supervisor: taskkill rc=%s out=%s err=%s",
                r.returncode,
                (r.stdout or "")[:300],
                (r.stderr or "")[:300],
            )
        elif gone:
            log.debug(
                "supervisor: taskkill skipped (pid already exited): %s",
                (r.stderr or "").strip()[:200],
            )
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
        return

    try:
        pgid = os.getpgid(pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except ProcessLookupError:
            proc.kill()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass


def run_supervisor(
    cfg: Config,
    *,
    python_exe: str,
    serve_argv_extra: list[str],
    maintainer_interval_sec: float,
    restart_after_every_maintainer: bool,
) -> None:
    """Blocking loop until Ctrl+C."""
    serve_argv = [python_exe, "-m", "swarm", "serve", *serve_argv_extra]
    proc: subprocess.Popen | None = None

    def start_serve() -> subprocess.Popen:
        log.warning("supervisor: starting %s", serve_argv)
        kw: dict = {"cwd": str(REPO_ROOT)}
        # Unix: new session so ``killpg`` only hits serve + its daemon/discord children.
        if sys.platform != "win32":
            kw["start_new_session"] = True
        return subprocess.Popen(serve_argv, **kw)

    proc = start_serve()

    try:
        while True:
            time.sleep(max(10.0, maintainer_interval_sec))

            if proc.poll() is not None:
                log.error(
                    "supervisor: serve exited early code=%s — restarting",
                    proc.returncode,
                )
                proc = start_serve()
                continue

            log.info("supervisor: maintainer cycle")
            try:
                summary = run_maintainer_cycle(cfg)
                log.info("supervisor: maintainer status=%s", summary.get("status"))
            except Exception as e:  # noqa: BLE001
                log.exception("supervisor: maintainer failed: %s", e)

            flag_path = restart_flag_path(cfg)
            need_restart = restart_after_every_maintainer or flag_path.is_file()
            reason = None
            if need_restart:
                reason = take_restart_reason_if_restarting(
                    cfg, will_restart=True
                )
                if restart_after_every_maintainer and not reason:
                    reason = "--restart-after-maintainer"
                log.warning(
                    "supervisor: restarting serve (reason=%s)",
                    reason or "flag",
                )
                _terminate_process_tree(proc)
                proc = start_serve()
    except KeyboardInterrupt:
        log.info("supervisor: interrupted — stopping serve tree")
        if proc is not None:
            _terminate_process_tree(proc)
